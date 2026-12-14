"""Tests for ISS-049: multi-episode experiment runner semantics."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from codeagent.agent_loop import ModelResponse
from codeagent.execution import CommandResult
from codeagent.experiment_runner import (
    EpisodeSpec,
    ExperimentRunner,
    MatrixError,
)
from codeagent.schemas import ExperimentConfig
from codeagent.store import ResultStore


def _config(**overrides: Any) -> ExperimentConfig:
    base: dict[str, Any] = {
        "experiment_id": "runner-test",
        "model_name": "scripted",
        "temperature": 0.0,
        "max_steps": 10,
        "tools_enabled": ["view", "search", "edit", "run", "submit"],
    }
    base.update(overrides)
    return ExperimentConfig.model_validate(base)


def _source(tmp_path: Path, name: str = "task") -> Path:
    src = tmp_path / name
    src.mkdir(parents=True, exist_ok=True)
    (src / "a.py").write_text("x = 1\n", encoding="utf-8")
    return src


def _digest(path: Path) -> str:
    return hashlib.sha256((path / "a.py").read_bytes()).hexdigest()


class ScriptedModel:
    """First turn optionally edits, then submits; can be told to raise."""

    def __init__(self, *, fail: bool = False, edit: bool = False) -> None:
        self.fail = fail
        self.edit = edit
        self.turn = 0

    async def complete(self, messages: Any) -> ModelResponse:
        if self.fail:
            raise RuntimeError("model exploded")
        self.turn += 1
        if self.edit and self.turn == 1:
            content = (
                '<tool_call>\n{"name": "edit", "arguments": {"path": "a.py", '
                '"old_str": "x = 1", "new_str": "x = 2"}}\n</tool_call>'
            )
        else:
            content = (
                '<tool_call>\n{"name": "submit", "arguments": {"message": "done"}}\n</tool_call>'
            )
        return ModelResponse(content=content, prompt_tokens=10, completion_tokens=5)


class FakeExecutor:
    def __init__(self) -> None:
        self.closed = False

    def execute(self, command, *, cwd, timeout_s, max_bytes):
        return CommandResult(returncode=0, stdout=b"ok")

    def close(self) -> None:
        self.closed = True


def _runner(tmp_path: Path, model: Any, **kwargs: Any) -> ExperimentRunner:
    return ExperimentRunner(
        results_db=tmp_path / "results.duckdb",
        work_root=tmp_path / "work",
        trace_dir=tmp_path / "traces",
        manifest_id="test-manifest-v1",
        model_factory=lambda config: model,
        executor_factory=lambda ws, config: FakeExecutor(),
        **kwargs,
    )


async def test_matrix_executes_and_persists_each_episode(tmp_path: Path):
    src = _source(tmp_path)
    model = ScriptedModel()
    runner = _runner(tmp_path, model)
    specs = [
        EpisodeSpec("task-a", "arm1", 0, _config(), src),
        EpisodeSpec("task-a", "arm1", 1, _config(), src),
        EpisodeSpec("task-a", "arm2", 0, _config(temperature=0.5), src),
    ]
    summary = await runner.run_matrix(specs)
    assert summary.scheduled == 3
    assert summary.executed == 3
    assert summary.rows_persisted == 3
    assert summary.reconciled is True
    with ResultStore(tmp_path / "results.duckdb") as store:
        rows = store.rows()
        assert len(rows) == 3
        assert {r.outcome for r in rows} == {"pass"}
        assert {(r.arm, r.seed) for r in rows} == {("arm1", 0), ("arm1", 1), ("arm2", 0)}
        assert all(r.config_hash for r in rows)
        assert all(r.manifest_id == "test-manifest-v1" for r in rows)


async def test_resume_skips_terminal_and_retries_errors(tmp_path: Path):
    src = _source(tmp_path)
    failing = _runner(tmp_path, ScriptedModel(fail=True))
    spec = EpisodeSpec("task-a", "arm1", 0, _config(), src)
    first = await failing.run_matrix([spec])
    assert first.executed == 1
    assert first.failed_episodes == 1
    with ResultStore(tmp_path / "results.duckdb") as store:
        assert store.count() == 1
        assert store.rows()[0].outcome == "error"

    # Retry with a working model: error row is retried, new row appended.
    working = _runner(tmp_path, ScriptedModel())
    second = await working.run_matrix([spec])
    assert second.executed == 1
    with ResultStore(tmp_path / "results.duckdb") as store:
        rows = store.rows()
        assert len(rows) == 2
        assert rows[-1].outcome == "pass"

    # Third run: terminal pass row -> skipped, nothing executed.
    third = await working.run_matrix([spec])
    assert third.executed == 0
    assert third.skipped_resumed == 1
    with ResultStore(tmp_path / "results.duckdb") as store:
        assert store.count() == 2


async def test_duplicate_keys_abort_before_execution(tmp_path: Path):
    src = _source(tmp_path)
    runner = _runner(tmp_path, ScriptedModel())
    spec = EpisodeSpec("task-a", "arm1", 0, _config(), src)
    with pytest.raises(MatrixError, match="duplicate"):
        await runner.run_matrix([spec, spec])
    assert not (tmp_path / "results.duckdb").exists()


async def test_manifest_mismatch_aborts(tmp_path: Path):
    src = _source(tmp_path)
    runner = _runner(tmp_path, ScriptedModel())
    spec = EpisodeSpec("task-a", "arm1", 0, _config(), src)
    await runner.run_matrix([spec])
    other = _runner(tmp_path, ScriptedModel())
    other.manifest_id = "different-manifest"
    with pytest.raises(MatrixError, match="manifest mismatch"):
        await other.run_matrix([spec])


async def test_episode_failure_does_not_abort_siblings(tmp_path: Path):
    src = _source(tmp_path)
    models = [ScriptedModel(fail=True), ScriptedModel()]
    calls = {"n": 0}

    def factory(config: Any) -> Any:
        model = models[min(calls["n"], len(models) - 1)]
        calls["n"] += 1
        return model

    runner = ExperimentRunner(
        results_db=tmp_path / "results.duckdb",
        work_root=tmp_path / "work",
        trace_dir=tmp_path / "traces",
        manifest_id="m1",
        model_factory=factory,
        executor_factory=lambda ws, config: FakeExecutor(),
    )
    specs = [
        EpisodeSpec("task-a", "arm1", 0, _config(), src),
        EpisodeSpec("task-a", "arm1", 1, _config(), src),
    ]
    summary = await runner.run_matrix(specs)
    assert summary.executed == 2
    assert summary.failed_episodes == 1
    assert summary.reconciled is True
    with ResultStore(tmp_path / "results.duckdb") as store:
        assert [r.outcome for r in store.rows()] == ["error", "pass"]


async def test_workspace_isolation_pristine_source_unchanged(tmp_path: Path):
    src = _source(tmp_path)
    before = _digest(src)
    runner = _runner(tmp_path, ScriptedModel(edit=True))
    spec = EpisodeSpec("task-a", "arm1", 0, _config(), src)
    summary = await runner.run_matrix([spec])
    assert summary.executed == 1
    assert _digest(src) == before
    episode_file = tmp_path / "work" / "task-a-arm1-0" / "a.py"
    assert episode_file.read_text(encoding="utf-8") == "x = 2\n"


async def test_empty_matrix_rejected(tmp_path: Path):
    runner = _runner(tmp_path, ScriptedModel())
    with pytest.raises(MatrixError, match="at least one"):
        await runner.run_matrix([])


async def test_preflight_executor_failure_aborts_before_rows(tmp_path: Path):
    src = _source(tmp_path)

    def bad_factory(workspace: Any, config: Any) -> Any:
        raise RuntimeError("no docker")

    runner = ExperimentRunner(
        results_db=tmp_path / "results.duckdb",
        work_root=tmp_path / "work",
        trace_dir=tmp_path / "traces",
        manifest_id="m1",
        model_factory=lambda config: ScriptedModel(),
        executor_factory=bad_factory,
    )
    with pytest.raises(MatrixError, match="executor unavailable"):
        await runner.run_matrix([EpisodeSpec("task-a", "arm1", 0, _config(), src)])
    with ResultStore(tmp_path / "results.duckdb") as store:
        assert store.count() == 0
