"""Multi-episode experiment runner (ISS-049).

Runs a task x seed x arm matrix through `AgentLoop`, persisting exactly one
`ResultRow` per executed episode to a `ResultStore`. Semantics:

- Episode key = `(task_id, arm, seed, config_hash, manifest_id)`; the matrix
  must be unique by key or execution aborts before any episode runs.
- Resume: keys with terminal rows (`pass`/`fail`) are skipped; `error` rows
  are retried and the new row supersedes by recency (the store is
  append-only; aggregates should use the latest row per key).
- Every episode runs in a fresh copy of its pristine task workspace; the
  source workspace is never mutated. Executors are created per episode via
  the factory (sandboxed by default through `make_executor`) and closed.
- Per-episode exceptions synthesize an `error` row and never abort siblings;
  infrastructure failures (invalid matrix, manifest mismatch, executor
  construction) abort before the matrix starts.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from codeagent.agent_loop import AgentLoop, EpisodeResult, LoopState
from codeagent.chat_template import ChatMessage
from codeagent.context import ContextPolicy
from codeagent.execution import CommandExecutor, make_executor
from codeagent.sandbox import sandbox_limits_to_config
from codeagent.schemas import (
    BudgetSpec,
    EventKind,
    ExperimentConfig,
    ResultRow,
    StopReason,
)
from codeagent.store import ResultStore, episode_to_result_row
from codeagent.tools import CoreToolRegistry
from codeagent.trace import TraceReader, TraceWriter

if TYPE_CHECKING:
    from codeagent.agent_loop import ModelAdapter
    from codeagent.hooks import HookRunner

__all__ = [
    "EpisodeOutcome",
    "EpisodeSpec",
    "ExperimentRunner",
    "MatrixError",
    "MatrixSummary",
]

ModelFactory = Callable[[ExperimentConfig], "ModelAdapter"]
ExecutorFactory = Callable[[Path, ExperimentConfig], CommandExecutor]
HookFactory = Callable[[ExperimentConfig], "HookRunner | None"]


class MatrixError(RuntimeError):
    """Raised when a matrix cannot start (validation/infrastructure)."""


@dataclass(frozen=True)
class EpisodeSpec:
    """One cell of the experiment matrix."""

    task_id: str
    arm: str
    seed: int
    config: ExperimentConfig
    workspace_source: Path
    prompt: str | None = None


@dataclass
class EpisodeOutcome:
    task_id: str
    arm: str
    seed: int
    config_hash: str
    outcome: str
    stop_reason: str
    skipped: bool = False


@dataclass
class MatrixSummary:
    scheduled: int = 0
    executed: int = 0
    skipped_resumed: int = 0
    failed_episodes: int = 0
    rows_persisted: int = 0
    reconciled: bool = False
    outcomes: list[EpisodeOutcome] = field(default_factory=list)


def _git_head(path: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def _tamper_flag(trace_path: Path) -> bool:
    try:
        events = TraceReader(trace_path).events()
    except Exception:
        return False
    return any(
        e.kind == EventKind.hook_result
        and e.payload.get("hook") == "tamper"
        and e.payload.get("triggered") is True
        and e.payload.get("is_error") is True
        for e in events
    )


def _slug(spec: EpisodeSpec) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in spec.task_id)
    return f"{safe}-{spec.arm}-{spec.seed}"


class ExperimentRunner:
    """Runs episode matrices with resume and reconciliation (ISS-049)."""

    def __init__(
        self,
        *,
        results_db: str | Path,
        work_root: str | Path,
        trace_dir: str | Path,
        manifest_id: str,
        execution: str = "sandbox",
        model_factory: ModelFactory,
        executor_factory: ExecutorFactory | None = None,
        hook_factory: HookFactory | None = None,
    ) -> None:
        self.results_db = Path(results_db)
        self.work_root = Path(work_root)
        self.trace_dir = Path(trace_dir)
        self.manifest_id = manifest_id
        self.execution = execution
        self.model_factory = model_factory
        self.executor_factory = executor_factory
        self.hook_factory = hook_factory

    # -- configuration -----------------------------------------------------

    def _prepare_config(self, spec: EpisodeSpec) -> tuple[ExperimentConfig, str]:
        config = spec.config.model_copy(deep=True)
        if not config.git_commit:
            config.git_commit = _git_head(spec.workspace_source)
        config_hash = config.compute_hash()
        config.config_hash = config_hash
        return config, config_hash

    def _default_executor(self, workspace: Path, config: ExperimentConfig) -> CommandExecutor:
        return make_executor(
            self.execution,
            workspace,
            config=sandbox_limits_to_config(config.sandbox_limits),
        )

    def _make_executor(self, workspace: Path, config: ExperimentConfig) -> CommandExecutor:
        if self.executor_factory is not None:
            return self.executor_factory(workspace, config)
        return self._default_executor(workspace, config)

    # -- matrix execution --------------------------------------------------

    async def run_matrix(self, specs: list[EpisodeSpec]) -> MatrixSummary:
        if not specs:
            raise MatrixError("matrix must contain at least one episode")
        prepared: list[tuple[EpisodeSpec, ExperimentConfig, str]] = [
            (spec, *self._prepare_config(spec)) for spec in specs
        ]
        keys = [
            (spec.task_id, spec.arm, spec.seed, cfg_hash, self.manifest_id)
            for spec, _, cfg_hash in prepared
        ]
        if len(set(keys)) != len(keys):
            raise MatrixError("duplicate episode keys in matrix")

        self.work_root.mkdir(parents=True, exist_ok=True)
        self.trace_dir.mkdir(parents=True, exist_ok=True)
        self.results_db.parent.mkdir(parents=True, exist_ok=True)

        summary = MatrixSummary(scheduled=len(specs))
        with ResultStore(self.results_db) as store:
            existing = self._latest_by_key(store)
            self._check_manifest_consistency(store, prepared)
            self._preflight_executor(prepared[0][1])

            for spec, config, config_hash in prepared:
                key = (spec.task_id, spec.arm, spec.seed, config_hash, self.manifest_id)
                prior = existing.get(key)
                if prior is not None and prior.outcome in ("pass", "fail"):
                    summary.skipped_resumed += 1
                    summary.outcomes.append(
                        EpisodeOutcome(
                            spec.task_id,
                            spec.arm,
                            spec.seed,
                            config_hash,
                            prior.outcome,
                            prior.stop_reason.value,
                            skipped=True,
                        )
                    )
                    continue
                outcome = await self._run_episode(store, spec, config, config_hash)
                summary.outcomes.append(outcome)
                summary.executed += 1
                summary.rows_persisted += 1
                if outcome.outcome == "error" and outcome.stop_reason == "errored":
                    summary.failed_episodes += 1
                existing[key] = self._row_for_outcome(store, key)

            summary.reconciled = (
                summary.executed + summary.skipped_resumed == summary.scheduled
                and summary.rows_persisted == summary.executed
            )
        return summary

    def _latest_by_key(self, store: ResultStore) -> dict[tuple[Any, ...], ResultRow]:
        latest: dict[tuple[Any, ...], ResultRow] = {}
        for row in store.rows():
            key = (row.task_id, row.arm, row.seed, row.config_hash, row.manifest_id)
            latest[key] = row
        return latest

    def _check_manifest_consistency(
        self,
        store: ResultStore,
        prepared: list[tuple[EpisodeSpec, ExperimentConfig, str]],
    ) -> None:
        for row in store.rows():
            for spec, _config, cfg_hash in prepared:
                if (
                    row.task_id == spec.task_id
                    and row.arm == spec.arm
                    and row.seed == spec.seed
                    and row.config_hash == cfg_hash
                    and row.manifest_id != self.manifest_id
                ):
                    raise MatrixError(
                        f"manifest mismatch for {spec.task_id}/{spec.arm}/{spec.seed}: "
                        f"stored manifest '{row.manifest_id}' != '{self.manifest_id}'"
                    )

    def _preflight_executor(self, config: ExperimentConfig) -> None:
        probe_root = self.work_root / ".preflight"
        probe_root.mkdir(parents=True, exist_ok=True)
        try:
            executor = self._make_executor(probe_root, config)
            executor.close()
        except Exception as exc:
            raise MatrixError(f"executor unavailable: {exc}") from exc
        shutil.rmtree(probe_root, ignore_errors=True)

    def _row_for_outcome(self, store: ResultStore, key: tuple[Any, ...]) -> ResultRow:
        for row in reversed(store.rows()):
            if (row.task_id, row.arm, row.seed, row.config_hash, row.manifest_id) == key:
                return row
        raise AssertionError("persisted row missing after execution")

    async def _run_episode(
        self,
        store: ResultStore,
        spec: EpisodeSpec,
        config: ExperimentConfig,
        config_hash: str,
    ) -> EpisodeOutcome:
        started = time.monotonic()
        slug = _slug(spec)
        episode_ws = self.work_root / slug
        if episode_ws.exists():
            shutil.rmtree(episode_ws)
        shutil.copytree(spec.workspace_source, episode_ws)
        trace_path = self.trace_dir / f"{slug}.jsonl"
        prompt = spec.prompt
        if prompt is None:
            issue = spec.workspace_source / "issue.md"
            prompt = issue.read_text(encoding="utf-8") if issue.exists() else f"Fix {spec.task_id}"
        executor = self._make_executor(episode_ws, config)
        try:
            with TraceWriter(trace_path) as writer:
                hook_runner = self.hook_factory(config) if self.hook_factory else None
                if hook_runner is not None and hook_runner.verify is not None:
                    hook_runner.verify.executor = executor
                loop = AgentLoop(
                    budget=BudgetSpec(
                        max_steps=config.max_steps,
                        max_tokens=config.max_tokens,
                        max_wallclock_s=config.max_wallclock_s,
                        max_cost_usd=config.max_cost_usd,
                    ),
                    model=self.model_factory(config),
                    tools=CoreToolRegistry(
                        episode_ws,
                        executor=executor,
                        edit_format=config.edit_format,
                        enabled_tools=set(config.tools_enabled),
                    ),
                    trace_writer=writer,
                    run_id=slug,
                    workspace=episode_ws,
                    context_policy=ContextPolicy(config.context_policy),
                    hook_runner=hook_runner,
                )
                result = await loop.run([ChatMessage(role="user", content=prompt)])
        except Exception:
            result = EpisodeResult(
                run_id=slug,
                stop_reason=StopReason.errored,
                final_state=LoopState.errored,
                wallclock_s=max(0.0, time.monotonic() - started),
            )
        finally:
            executor.close()
        row = episode_to_result_row(
            result,
            task_id=spec.task_id,
            arm=spec.arm,
            seed=spec.seed,
            manifest_id=self.manifest_id,
            git_commit=config.git_commit,
            config_hash=config_hash,
            tamper_flag=_tamper_flag(trace_path),
        )
        store.append_row(row)
        return EpisodeOutcome(
            spec.task_id,
            spec.arm,
            spec.seed,
            config_hash,
            row.outcome,
            row.stop_reason.value,
        )
