"""Tests for ISS-043: ExperimentConfig wiring into the CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from codeagent.agent_loop import ModelResponse
from codeagent.cli import _make_hook_runner, _validate_tools_enabled, main
from codeagent.sandbox import sandbox_limits_to_config
from codeagent.schemas import ExperimentConfig, SandboxLimits
from codeagent.tools import CoreToolRegistry


def _config_dict(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "experiment_id": "exp-1",
        "model_name": "cfg-model",
        "temperature": 0.7,
        "max_steps": 7,
        "context_policy": "rolling_masking",
        "tools_enabled": ["view", "submit"],
        "sandbox_limits": {"memory_limit_mb": 512, "cpu_quota_us": 100_000, "pids_limit": 32},
    }
    base.update(overrides)
    return base


def _write_config(tmp_path: Path, **overrides: Any) -> Path:
    path = tmp_path / "exp.json"
    path.write_text(json.dumps(_config_dict(**overrides)), encoding="utf-8")
    return path


def test_sandbox_limits_mapping_defaults_and_custom():
    cfg = sandbox_limits_to_config(SandboxLimits())
    assert cfg.memory_limit_mb == 256
    assert cfg.cpu_quota == 50_000
    assert cfg.pids_limit == 64
    assert cfg.network_disabled is True

    custom = sandbox_limits_to_config(
        SandboxLimits(
            memory_limit_mb=512, cpu_quota_us=100_000, pids_limit=32, network_disabled=False
        ),
        image="img:1",
        user="agent",
    )
    assert custom.memory_limit_mb == 512
    assert custom.cpu_quota == 100_000
    assert custom.pids_limit == 32
    assert custom.network_disabled is False
    assert custom.image == "img:1"
    assert custom.user == "agent"


def test_hook_runner_from_config():
    assert _make_hook_runner(ExperimentConfig.model_validate(_config_dict())) is None
    runner = _make_hook_runner(
        ExperimentConfig.model_validate(_config_dict(hooks_enabled=["verify"]))
    )
    assert runner is not None
    assert runner.verify is not None
    with pytest.raises(ValueError, match="unknown hooks_enabled"):
        _make_hook_runner(ExperimentConfig.model_validate(_config_dict(hooks_enabled=["nope"])))
    with pytest.raises(ValueError, match="tamper.*requires protected"):
        _make_hook_runner(ExperimentConfig.model_validate(_config_dict(hooks_enabled=["tamper"])))


def test_validate_tools_enabled_rejects_unknown():
    _validate_tools_enabled(ExperimentConfig.model_validate(_config_dict()))
    with pytest.raises(ValueError, match="unknown tools_enabled"):
        _validate_tools_enabled(
            ExperimentConfig.model_validate(_config_dict(tools_enabled=["explode"]))
        )


def test_registry_enabled_tools_blocks_disabled(tmp_path: Path):
    registry = CoreToolRegistry(tmp_path, enabled_tools={"view"})
    result = registry.execute("submit", {"message": "x"})
    assert result.is_error
    assert "not enabled" in result.output


class _CapturingAdapter:
    captured: dict[str, Any] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        _CapturingAdapter.captured = {"args": args, "kwargs": kwargs}

    async def complete(self, messages: Any) -> ModelResponse:
        return ModelResponse(
            content=(
                '<tool_call>\n{"name": "submit", "arguments": {"message": "done"}}\n</tool_call>'
            ),
            prompt_tokens=5,
            completion_tokens=2,
        )


def _run_cli(tmp_path: Path, extra: list[str]) -> Any:
    cfg_path = _write_config(tmp_path)
    seen: dict[str, Any] = {}

    def fake_make_executor(mode: str, workspace: Path, config: Any = None) -> Any:
        from codeagent.execution import HostCommandExecutor

        seen["config"] = config
        return HostCommandExecutor()

    with (
        patch("codeagent.cli.HttpModelAdapter", _CapturingAdapter),
        patch("codeagent.cli.make_executor", fake_make_executor),
    ):
        result = CliRunner().invoke(
            main,
            [
                "run",
                "--prompt",
                "fix",
                "--workspace",
                str(tmp_path),
                "--trace",
                str(tmp_path / "t.jsonl"),
                "--execution",
                "host",
                "--experiment-config",
                str(cfg_path),
                *extra,
            ],
        )
    return result, seen


def test_config_drives_model_temperature_and_sandbox(tmp_path: Path):
    result, seen = _run_cli(tmp_path, [])
    assert result.exit_code == 0, result.output
    captured = _CapturingAdapter.captured
    assert captured["args"][1] == "cfg-model"
    assert captured["kwargs"]["temperature"] == 0.7
    assert "config hash:" in result.output
    cfg = seen["config"]
    assert cfg is not None
    assert cfg.memory_limit_mb == 512
    assert cfg.cpu_quota == 100_000
    assert cfg.pids_limit == 32


def test_cli_flags_override_config(tmp_path: Path):
    result, _ = _run_cli(tmp_path, ["--model", "cli-model", "--temperature", "0.1"])
    assert result.exit_code == 0, result.output
    captured = _CapturingAdapter.captured
    assert captured["args"][1] == "cli-model"
    assert captured["kwargs"]["temperature"] == 0.1


def test_config_hash_stable_and_persisted(tmp_path: Path):
    _write_config(tmp_path)
    hashes: list[str] = []
    for _ in range(2):
        result, _ = _run_cli(tmp_path, ["--results-db", str(tmp_path / "r.duckdb")])
        assert result.exit_code == 0, result.output
        hashes.append(
            next(
                line.split("config hash: ")[1].rstrip(")")
                for line in result.output.splitlines()
                if "config hash:" in line
            )
        )
    assert hashes[0] == hashes[1]
    from codeagent.store import ResultStore

    with ResultStore(tmp_path / "r.duckdb") as store:
        rows = store.rows()
        assert len(rows) == 2
        assert {r.config_hash for r in rows} == {hashes[0]}


def test_invalid_config_exits_cleanly(tmp_path: Path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"experiment_id": "x"}), encoding="utf-8")  # missing model_name
    result = CliRunner().invoke(
        main,
        [
            "run",
            "--prompt",
            "fix",
            "--workspace",
            str(tmp_path),
            "--execution",
            "host",
            "--experiment-config",
            str(bad),
        ],
    )
    assert result.exit_code == 1
    assert "invalid experiment config" in result.output
    assert "Traceback" not in result.output


def _golden_cassette(tmp_path: Path) -> Path:
    from codeagent.replay import Cassette, record_response

    cassette = Cassette(run_id="recorded")
    record_response(
        cassette,
        ModelResponse(
            content=(
                '<tool_call>\n{"name": "submit", "arguments": {"message": "done"}}\n</tool_call>'
            ),
            prompt_tokens=3,
            completion_tokens=1,
        ),
    )
    path = tmp_path / "cassette.json"
    cassette.save(path)
    return path


def _replay_with_config(tmp_path: Path, extra: list[str]) -> Any:
    cfg_path = _write_config(tmp_path)
    db = tmp_path / "replay.duckdb"
    result = CliRunner().invoke(
        main,
        [
            "replay",
            "--cassette",
            str(_golden_cassette(tmp_path)),
            "--workspace",
            str(tmp_path),
            "--trace",
            str(tmp_path / "replay.jsonl"),
            "--results-db",
            str(db),
            "--experiment-config",
            str(cfg_path),
            *extra,
        ],
    )
    return result, db


def test_replay_config_hash_matches_run_hash(tmp_path: Path):
    from codeagent.store import ResultStore

    run_result, _ = _run_cli(tmp_path, ["--results-db", str(tmp_path / "r.duckdb")])
    assert run_result.exit_code == 0, run_result.output
    run_hash = next(
        line.split("config hash: ")[1].rstrip(")")
        for line in run_result.output.splitlines()
        if "config hash:" in line
    )
    replay_result, db = _replay_with_config(tmp_path, [])
    assert replay_result.exit_code == 0, replay_result.output
    assert f"config hash: {run_hash}" in replay_result.output
    with ResultStore(db) as store:
        rows = store.rows()
        assert len(rows) == 1
        assert rows[0].config_hash == run_hash
        assert rows[0].seed == 0


def test_replay_flag_seed_overrides_config(tmp_path: Path):
    from codeagent.store import ResultStore

    result, db = _replay_with_config(tmp_path, ["--seed", "7"])
    assert result.exit_code == 0, result.output
    with ResultStore(db) as store:
        assert store.rows()[0].seed == 7


def test_replay_without_config_has_empty_hash(tmp_path: Path):
    from codeagent.store import ResultStore

    db = tmp_path / "r.duckdb"
    result = CliRunner().invoke(
        main,
        [
            "replay",
            "--cassette",
            str(_golden_cassette(tmp_path)),
            "--workspace",
            str(tmp_path),
            "--trace",
            str(tmp_path / "replay.jsonl"),
            "--results-db",
            str(db),
        ],
    )
    assert result.exit_code == 0, result.output
    with ResultStore(db) as store:
        assert store.rows()[0].config_hash == ""


def test_replay_invalid_config_exits_cleanly(tmp_path: Path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"experiment_id": "x"}), encoding="utf-8")
    result = CliRunner().invoke(
        main,
        [
            "replay",
            "--cassette",
            str(_golden_cassette(tmp_path)),
            "--workspace",
            str(tmp_path),
            "--experiment-config",
            str(bad),
        ],
    )
    assert result.exit_code == 1
    assert "invalid experiment config" in result.output
    assert "Traceback" not in result.output


def test_config_verify_hook_runs_after_edit_via_shared_executor(tmp_path: Path):
    """ISS-048: CLI shares the episode executor with VerifyHook."""
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    cfg_path = _write_config(
        tmp_path,
        hooks_enabled=["verify"],
        tools_enabled=["view", "search", "edit", "run", "submit"],
    )
    contents = [
        '<tool_call>\n{"name": "edit", "arguments": {"path": "a.py", '
        '"old_str": "x = 1", "new_str": "x = 2"}}\n</tool_call>',
        '<tool_call>\n{"name": "submit", "arguments": {"message": "done"}}\n</tool_call>',
    ]

    class SeqAdapter:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.contents = list(contents)

        async def complete(self, messages: Any) -> ModelResponse:
            return ModelResponse(content=self.contents.pop(0), prompt_tokens=5, completion_tokens=2)

    trace = tmp_path / "t.jsonl"
    with patch("codeagent.cli.HttpModelAdapter", SeqAdapter):
        result = CliRunner().invoke(
            main,
            [
                "run",
                "--prompt",
                "fix",
                "--workspace",
                str(tmp_path),
                "--trace",
                str(trace),
                "--execution",
                "host",
                "--experiment-config",
                str(cfg_path),
            ],
        )
    assert result.exit_code == 0, result.output
    assert "Stop reason: submitted" in result.output
    assert (tmp_path / "a.py").read_text(encoding="utf-8") == "x = 2\n"
    events_text = trace.read_text(encoding="utf-8")
    assert '"hook":"verify"' in events_text


def test_unknown_tool_in_config_exits_cleanly(tmp_path: Path):
    cfg_path = _write_config(tmp_path, tools_enabled=["explode"])
    result = CliRunner().invoke(
        main,
        [
            "run",
            "--prompt",
            "fix",
            "--workspace",
            str(tmp_path),
            "--execution",
            "host",
            "--experiment-config",
            str(cfg_path),
        ],
    )
    assert result.exit_code == 1
    assert "unknown tools_enabled" in result.output
