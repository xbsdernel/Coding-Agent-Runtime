"""CLI entry point for the Coding-Agent Runtime."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

import click

from codeagent import __version__
from codeagent.adapters import HttpModelAdapter
from codeagent.agent_loop import AgentLoop, EpisodeResult
from codeagent.chat_template import ChatMessage
from codeagent.client import AsyncChatClient, ChatClientError
from codeagent.context import ContextPolicy
from codeagent.execution import ExecutionError, make_executor
from codeagent.hooks import HookRunner, VerifyHook
from codeagent.replay import (
    Cassette,
    ReplayDivergenceError,
    ReplayModel,
    compare_traces,
)
from codeagent.sandbox import sandbox_limits_to_config
from codeagent.schemas import BudgetSpec, EventKind, ExperimentConfig, StopReason
from codeagent.store import ResultStore, ResultStoreError, episode_to_result_row
from codeagent.tools import CoreToolRegistry, EditFormat, get_core_tool_definitions
from codeagent.trace import TraceReader, TraceWriter
from codeagent.viewer import load_trace, render_markdown


def _git_describe() -> str:
    """Return `git describe --tags --always --dirty` or 'unknown'."""
    try:
        result = subprocess.run(
            ["git", "describe", "--tags", "--always", "--dirty", "--long"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
        result = subprocess.run(
            ["git", "describe", "--tags", "--always", "--dirty"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.stdout.strip() if result.returncode == 0 else "unknown"
    except Exception:
        return "unknown"


def _is_dirty(path: Path | str = ".") -> bool:
    """Return True if ``path`` is a git tree with uncommitted/untracked changes."""
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return False
        return bool(result.stdout.strip())
    except Exception:
        return False


def _default_run_id() -> str:
    return f"run-{uuid.uuid4().hex[:8]}"


def _budget_options(f: Any) -> Any:
    """Shared budget flags for `run` and `replay`."""
    f = click.option("--max-steps", type=click.IntRange(min=1), default=20, show_default=True)(f)
    f = click.option(
        "--max-tokens",
        type=click.IntRange(min=1),
        default=100_000,
        show_default=True,
        help="Cumulative prompt + completion tokens.",
    )(f)
    f = click.option(
        "--max-wallclock",
        type=click.FloatRange(min=1.0),
        default=600.0,
        show_default=True,
        help="Wall-clock budget in seconds.",
    )(f)
    f = click.option(
        "--max-cost",
        type=click.FloatRange(min=0.001),
        default=5.0,
        show_default=True,
        help="Cumulative cost budget in USD.",
    )(f)
    return f


def _result_options(f: Any) -> Any:
    """Shared result-store flags for `run` and `replay` (ISS-042)."""
    f = click.option(
        "--results-db",
        "results_db",
        default=None,
        type=click.Path(dir_okay=False, path_type=Path),
        help="Append this episode as a ResultRow to this DuckDB database.",
    )(f)
    f = click.option("--task-id", default="manual", show_default=True)(f)
    f = click.option("--arm", default="default", show_default=True)(f)
    f = click.option("--seed", type=int, default=0, show_default=True)(f)
    f = click.option("--manifest-id", default="manual", show_default=True)(f)
    return f


def _trace_tamper_flag(trace_path: Path) -> bool:
    """True if the trace records a triggered tamper hook error."""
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


def _git_head(path: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


def _load_experiment_config(path: Path) -> ExperimentConfig:
    """Load a JSON ExperimentConfig; raise ValueError with a clean message."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid experiment config '{path}': {exc}") from exc
    try:
        return ExperimentConfig.model_validate(data)
    except Exception as exc:  # pydantic ValidationError
        raise ValueError(f"invalid experiment config '{path}': {exc}") from exc


def _make_hook_runner(config: ExperimentConfig) -> HookRunner | None:
    """Build a HookRunner from `hooks_enabled` (ISS-043).

    ``plan`` and ``verify`` are supported (verify uses the default
    ``python -m pytest -q`` command). ``tamper`` requires protected test
    files this CLI does not know, so it fails loudly instead of silently
    doing nothing. Unknown names also fail loudly.
    """
    names = list(config.hooks_enabled)
    if not names:
        return None
    unknown = [n for n in names if n not in ("plan", "verify", "tamper")]
    if unknown:
        raise ValueError(f"unknown hooks_enabled entries: {unknown}")
    if "tamper" in names:
        raise ValueError(
            "hooks_enabled 'tamper' requires protected test files; "
            "pass a HookRunner programmatically instead of --experiment-config"
        )
    verify = VerifyHook([sys.executable, "-m", "pytest", "-q"]) if "verify" in names else None
    return HookRunner(verify=verify)


def _validate_tools_enabled(config: ExperimentConfig) -> None:
    known = set(get_core_tool_definitions())
    unknown = [t for t in config.tools_enabled if t not in known]
    if unknown:
        raise ValueError(f"unknown tools_enabled entries: {unknown}")


def _flag_was_set(ctx: click.Context, name: str) -> bool:
    source = ctx.get_parameter_source(name)
    return source is not None and source.name == "COMMANDLINE"


@dataclass
class _ResolvedConfig:
    """Outcome of resolving an optional ExperimentConfig against CLI flags."""

    values: dict[str, Any] = field(default_factory=dict)
    config: ExperimentConfig | None = None
    config_hash: str = ""
    hook_runner: HookRunner | None = None
    enabled_tools: list[str] | None = None
    edit_format: str = "search_replace"
    sandbox_config: Any = None


def _resolve_experiment_config(
    ctx: click.Context,
    path: Path | None,
    workspace: Path,
    values: dict[str, Any],
) -> _ResolvedConfig:
    """Load `path` (if given) and let it fill any values not set by flags.

    Raises ValueError with a clean message for invalid configs; callers
    convert that to a CLI failure. Shared by `run` and `replay` (ISS-046).
    """
    resolved = _ResolvedConfig(values=dict(values))
    if path is None:
        return resolved
    config = _load_experiment_config(path)
    _validate_tools_enabled(config)
    resolved.hook_runner = _make_hook_runner(config)
    try:
        EditFormat(config.edit_format)
    except ValueError as exc:
        raise ValueError(
            f"invalid edit_format '{config.edit_format}' in experiment config"
        ) from exc
    try:
        ContextPolicy(config.context_policy)
    except ValueError as exc:
        raise ValueError(
            f"invalid context_policy '{config.context_policy}' in experiment config"
        ) from exc
    if not config.git_commit:
        config.git_commit = _git_head(workspace)
    resolved.config_hash = config.compute_hash()
    config.config_hash = resolved.config_hash
    resolved.config = config
    updates: dict[str, Any] = {
        "model": config.model_name,
        "temperature": config.temperature,
        "max_steps": config.max_steps,
        "max_tokens": config.max_tokens,
        "max_wallclock": config.max_wallclock_s,
        "max_cost": config.max_cost_usd,
    }
    for key, value in updates.items():
        if key in resolved.values and not _flag_was_set(ctx, key):
            resolved.values[key] = value
    if resolved.values.get("context_policy") is None and "context_policy" in resolved.values:
        resolved.values["context_policy"] = config.context_policy
    if "seed" in resolved.values and not _flag_was_set(ctx, "seed") and config.seed is not None:
        resolved.values["seed"] = config.seed
    resolved.edit_format = config.edit_format
    resolved.enabled_tools = list(config.tools_enabled)
    resolved.sandbox_config = sandbox_limits_to_config(config.sandbox_limits)
    return resolved


def _append_result(
    result: EpisodeResult,
    trace_file: Path,
    *,
    results_db: Path | None,
    task_id: str,
    arm: str,
    seed: int,
    manifest_id: str,
    workspace: Path,
    config_hash: str = "",
) -> None:
    """Persist one episode row; clean CLI failure on store errors."""
    if results_db is None:
        return
    row = episode_to_result_row(
        result,
        task_id=task_id,
        arm=arm,
        seed=seed,
        manifest_id=manifest_id,
        git_commit=_git_head(workspace),
        config_hash=config_hash,
        tamper_flag=_trace_tamper_flag(trace_file),
    )
    try:
        with ResultStore(results_db) as store:
            store.append_row(row)
    except (ResultStoreError, OSError, ValueError) as exc:
        _fail(f"failed to persist result row: {exc}")
    click.echo(f"ResultRow appended to {results_db} (outcome: {row.outcome})")


def _make_budget(
    max_steps: int, max_tokens: int, max_wallclock: float, max_cost: float
) -> BudgetSpec:
    return BudgetSpec(
        max_steps=max_steps,
        max_tokens=max_tokens,
        max_wallclock_s=max_wallclock,
        max_cost_usd=max_cost,
    )


def _print_result(result: EpisodeResult, trace_path: Path) -> None:
    click.echo(f"Run: {result.run_id}")
    click.echo(f"Stop reason: {result.stop_reason.value}")
    click.echo(f"Steps: {result.steps_used}")
    click.echo(
        f"Tokens: prompt {result.prompt_tokens} (cached {result.cached_tokens}), "
        f"completion {result.completion_tokens}"
    )
    click.echo(f"Cost: ${result.cost_usd:.6f}")
    click.echo(f"Trace: {trace_path}")


def _fail(message: str) -> NoReturn:
    click.secho(f"ERROR: {message}", fg="red", err=True)
    raise SystemExit(1)


def _version_callback(ctx: click.Context, param: click.Parameter, value: bool) -> None:
    """Print version with full git describe stamping and exit."""
    if not value or ctx.resilient_parsing:
        return
    click.echo(f"codeagent {__version__} ({_git_describe()})")
    ctx.exit()


@click.group()
@click.option(
    "--version",
    is_flag=True,
    callback=_version_callback,
    expose_value=False,
    is_eager=True,
    help="Show the version and exit.",
)
def main() -> None:
    """Coding-Agent Runtime — autonomous code-repair agent framework."""


@main.command()
def info() -> None:
    """Print runtime version and git state."""
    desc = _git_describe()
    click.echo(f"codeagent {__version__} (git: {desc})")


@main.command()
@click.option("--prompt", required=True, help="Task prompt for the episode.")
@click.option(
    "--workspace",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Repository/workspace the tools operate on.",
)
@click.option(
    "--base-url",
    default="http://127.0.0.1:8000",
    show_default=True,
    envvar="CODEAGENT_BASE_URL",
    help="OpenAI-compatible server base URL.",
)
@click.option(
    "--model",
    default="model",
    show_default=True,
    envvar="CODEAGENT_MODEL",
    help="Model name sent to the server.",
)
@click.option("--temperature", type=click.FloatRange(min=0.0), default=0.0, show_default=True)
@click.option(
    "--cost-per-1k-prompt",
    type=click.FloatRange(min=0.0),
    default=0.0,
    show_default=True,
    help="USD per 1k prompt tokens (0 disables cost tracking).",
)
@click.option(
    "--cost-per-1k-completion",
    type=click.FloatRange(min=0.0),
    default=0.0,
    show_default=True,
    help="USD per 1k completion tokens (0 disables cost tracking).",
)
@click.option(
    "--cost-per-1k-cached",
    type=click.FloatRange(min=0.0),
    default=None,
    help="USD per 1k cached prompt tokens (default: same as prompt rate).",
)
@click.option("--run-id", default=None, help="Run identifier (default: generated).")
@click.option(
    "--trace",
    "trace_path",
    default=None,
    type=click.Path(dir_okay=False, path_type=Path),
    help="JSONL trace output (default: traces/<run-id>.jsonl).",
)
@click.option(
    "--cassette",
    "cassette_path",
    default=None,
    type=click.Path(dir_okay=False, path_type=Path),
    help="Record model responses to this cassette JSON file.",
)
@click.option(
    "--context-policy",
    type=click.Choice([p.value for p in ContextPolicy]),
    default=None,
    help="Context policy applied before every model call.",
)
@click.option(
    "--execution",
    type=click.Choice(["auto", "sandbox", "host"]),
    default="auto",
    show_default=True,
    help="Command execution backend for the run tool. 'auto' uses the Docker "
    "sandbox when available and fails closed otherwise; 'host' is an explicit opt-in.",
)
@click.option(
    "--experiment-config",
    "experiment_config_path",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON ExperimentConfig file; explicit CLI flags override it.",
)
@_result_options
@_budget_options
@click.pass_context
def run(
    ctx: click.Context,
    prompt: str,
    workspace: Path,
    base_url: str,
    model: str,
    temperature: float,
    cost_per_1k_prompt: float,
    cost_per_1k_completion: float,
    cost_per_1k_cached: float | None,
    run_id: str | None,
    trace_path: Path | None,
    cassette_path: Path | None,
    context_policy: str | None,
    execution: str,
    results_db: Path | None,
    task_id: str,
    arm: str,
    seed: int,
    manifest_id: str,
    experiment_config_path: Path | None,
    max_steps: int,
    max_tokens: int,
    max_wallclock: float,
    max_cost: float,
) -> None:
    """Execute one agent episode against a live chat-completions server."""
    workspace_path = Path(workspace).resolve()
    if not workspace_path.is_dir():
        _fail(f"workspace is not a directory: {workspace_path}")
    if _is_dirty(workspace_path):
        click.secho("ERROR: Refusing to run on a dirty working tree.", fg="red", err=True)
        click.echo("Commit or stash your changes first.", err=True)
        raise SystemExit(1)

    try:
        resolved = _resolve_experiment_config(
            ctx,
            experiment_config_path,
            workspace_path,
            {
                "model": model,
                "temperature": temperature,
                "max_steps": max_steps,
                "max_tokens": max_tokens,
                "max_wallclock": max_wallclock,
                "max_cost": max_cost,
                "context_policy": context_policy,
                "seed": seed,
            },
        )
    except ValueError as exc:
        _fail(str(exc))
    config_hash = resolved.config_hash
    hook_runner = resolved.hook_runner
    enabled_tools = resolved.enabled_tools
    edit_format = resolved.edit_format
    sandbox_config = resolved.sandbox_config
    model = resolved.values["model"]
    temperature = resolved.values["temperature"]
    max_steps = resolved.values["max_steps"]
    max_tokens = resolved.values["max_tokens"]
    max_wallclock = resolved.values["max_wallclock"]
    max_cost = resolved.values["max_cost"]
    context_policy = resolved.values["context_policy"]
    seed = resolved.values["seed"]
    if resolved.config is not None:
        click.echo(f"Experiment: {resolved.config.experiment_id} (config hash: {config_hash})")

    try:
        executor = make_executor(execution, workspace_path, config=sandbox_config)
    except ExecutionError as exc:
        _fail(str(exc))

    run_id = run_id or _default_run_id()
    trace_file = Path(trace_path) if trace_path else Path("traces") / f"{run_id}.jsonl"
    budget = _make_budget(max_steps, max_tokens, max_wallclock, max_cost)
    writer = TraceWriter(trace_file)

    try:
        with writer:
            result = asyncio.run(
                _live_episode(
                    prompt=prompt,
                    workspace=workspace_path,
                    base_url=base_url,
                    model=model,
                    temperature=temperature,
                    cost_per_1k_prompt=cost_per_1k_prompt,
                    cost_per_1k_completion=cost_per_1k_completion,
                    cost_per_1k_cached=cost_per_1k_cached,
                    budget=budget,
                    writer=writer,
                    run_id=run_id,
                    cassette_path=cassette_path,
                    context_policy=context_policy,
                    executor=executor,
                    hook_runner=hook_runner,
                    edit_format=edit_format,
                    enabled_tools=enabled_tools,
                )
            )
    except (ChatClientError, OSError, ReplayDivergenceError) as exc:
        _fail(str(exc))

    _print_result(result, trace_file)
    if cassette_path is not None:
        click.echo(f"Cassette: {cassette_path}")
    _append_result(
        result,
        trace_file,
        results_db=results_db,
        task_id=task_id,
        arm=arm,
        seed=seed,
        manifest_id=manifest_id,
        workspace=workspace_path,
        config_hash=config_hash,
    )
    if result.stop_reason == StopReason.errored:
        _fail("episode ended errored: model adapter failed after retries (see trace)")


async def _live_episode(
    *,
    prompt: str,
    workspace: Path,
    base_url: str,
    model: str,
    temperature: float,
    cost_per_1k_prompt: float,
    cost_per_1k_completion: float,
    budget: BudgetSpec,
    writer: TraceWriter,
    run_id: str,
    cassette_path: Path | None,
    context_policy: str | None,
    executor: Any = None,
    cost_per_1k_cached: float | None = None,
    hook_runner: Any = None,
    edit_format: str = "search_replace",
    enabled_tools: list[str] | None = None,
) -> EpisodeResult:
    """Run one live episode, optionally recording model responses."""
    cassette = Cassette(run_id=run_id) if cassette_path is not None else None
    async with AsyncChatClient(base_url=base_url) as client:
        adapter = HttpModelAdapter(
            client,
            model,
            temperature=temperature,
            cost_per_1k_prompt=cost_per_1k_prompt,
            cost_per_1k_completion=cost_per_1k_completion,
            cost_per_1k_cached_prompt=cost_per_1k_cached,
            cassette=cassette,
        )
        # Verification must run inside the same boundary (ISS-048): share
        # the episode executor with the verify hook when both are present.
        if hook_runner is not None and hook_runner.verify is not None and executor is not None:
            hook_runner.verify.executor = executor
        loop = AgentLoop(
            budget=budget,
            model=adapter,
            tools=CoreToolRegistry(
                workspace, executor=executor, edit_format=edit_format, enabled_tools=enabled_tools
            ),
            trace_writer=writer,
            run_id=run_id,
            workspace=workspace,
            context_policy=context_policy,
            hook_runner=hook_runner,
        )
        result = await loop.run([ChatMessage(role="user", content=prompt)])
    if cassette is not None and cassette_path is not None:
        cassette.save(cassette_path)
    return result


@main.command()
@click.option(
    "--cassette",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Cassette produced by `codeagent run --cassette`.",
)
@click.option(
    "--workspace",
    default=".",
    show_default=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Workspace tools execute against (use a pristine copy).",
)
@click.option("--prompt", default="fix it", show_default=True, help="Task prompt.")
@click.option("--run-id", default="replay", show_default=True)
@click.option(
    "--trace",
    "trace_path",
    default=None,
    type=click.Path(dir_okay=False, path_type=Path),
    help="Replay trace output (default: traces/<run-id>.jsonl).",
)
@click.option(
    "--compare",
    "compare_path",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Recorded trace to diff against; exits 1 on any divergence.",
)
@click.option(
    "--context-policy",
    type=click.Choice([p.value for p in ContextPolicy]),
    default=None,
    help="Context policy applied before every model call.",
)
@click.option(
    "--experiment-config",
    "experiment_config_path",
    default=None,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON ExperimentConfig file; explicit CLI flags override it.",
)
@_result_options
@_budget_options
@click.pass_context
def replay(
    ctx: click.Context,
    cassette: Path,
    workspace: Path,
    prompt: str,
    run_id: str,
    trace_path: Path | None,
    compare_path: Path | None,
    context_policy: str | None,
    results_db: Path | None,
    task_id: str,
    arm: str,
    seed: int,
    manifest_id: str,
    experiment_config_path: Path | None,
    max_steps: int,
    max_tokens: int,
    max_wallclock: float,
    max_cost: float,
) -> None:
    """Replay a recorded cassette through the agent loop (no model server)."""
    workspace_path = Path(workspace).resolve()
    if not workspace_path.is_dir():
        _fail(f"workspace is not a directory: {workspace_path}")
    try:
        resolved = _resolve_experiment_config(
            ctx,
            experiment_config_path,
            workspace_path,
            {
                "max_steps": max_steps,
                "max_tokens": max_tokens,
                "max_wallclock": max_wallclock,
                "max_cost": max_cost,
                "context_policy": context_policy,
                "seed": seed,
            },
        )
    except ValueError as exc:
        _fail(str(exc))
    config_hash = resolved.config_hash
    max_steps = resolved.values["max_steps"]
    max_tokens = resolved.values["max_tokens"]
    max_wallclock = resolved.values["max_wallclock"]
    max_cost = resolved.values["max_cost"]
    context_policy = resolved.values["context_policy"]
    seed = resolved.values["seed"]
    if resolved.config is not None:
        click.echo(f"Experiment: {resolved.config.experiment_id} (config hash: {config_hash})")
    trace_file = Path(trace_path) if trace_path else Path("traces") / f"{run_id}.jsonl"
    budget = _make_budget(max_steps, max_tokens, max_wallclock, max_cost)
    writer = TraceWriter(trace_file)
    try:
        loaded = Cassette.load(cassette)
        loop = AgentLoop(
            budget=budget,
            model=ReplayModel(loaded),
            tools=CoreToolRegistry(workspace_path),
            trace_writer=writer,
            run_id=run_id,
            workspace=workspace_path,
            context_policy=context_policy,
        )
        with writer:
            result = asyncio.run(loop.run([ChatMessage(role="user", content=prompt)]))
    except (ReplayDivergenceError, ValueError, OSError) as exc:
        _fail(str(exc))

    _print_result(result, trace_file)
    _append_result(
        result,
        trace_file,
        results_db=results_db,
        task_id=task_id,
        arm=arm,
        seed=seed,
        manifest_id=manifest_id,
        workspace=workspace_path,
        config_hash=config_hash,
    )
    if compare_path is not None:
        divergences = compare_traces(compare_path, trace_file)
        if divergences:
            for divergence in divergences:
                click.echo(
                    f"divergence at event {divergence.index}: {divergence.field}: "
                    f"expected {divergence.expected!r}, got {divergence.actual!r}"
                )
            click.secho(f"REPLAY DIVERGED: {len(divergences)} difference(s).", fg="red", err=True)
            raise SystemExit(1)
        click.echo("Replay matches recorded trace: 0 divergences.")


@main.command(name="view-trace")
@click.option(
    "--trace",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSONL trace to render.",
)
@click.option(
    "--output",
    default=None,
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write Markdown here (default: stdout).",
)
def view_trace(trace: Path, output: Path | None) -> None:
    """Render a trace as a Markdown step/context report."""
    try:
        markdown = render_markdown(load_trace(trace))
    except (ValueError, OSError) as exc:
        _fail(str(exc))
    if output is None:
        click.echo(markdown, nl=False)
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(markdown, encoding="utf-8")
        click.echo(f"Trace report written to {output}")


if __name__ == "__main__":
    main()
