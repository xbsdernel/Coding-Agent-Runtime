"""Tests for the CLI entry point."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from codeagent.agent_loop import ModelResponse
from codeagent.cli import _git_describe, _is_dirty, main
from codeagent.execution import ExecutionError
from codeagent.replay import Cassette, record_response
from codeagent.schemas import EventKind
from codeagent.trace import TraceWriter


class TestCLI:
    def test_help(self):
        runner = CliRunner()
        result = runner.invoke(main, ["--help"])
        assert result.exit_code == 0
        assert "Coding-Agent Runtime" in result.output

    def test_version_shows_git_stamp(self):
        runner = CliRunner()
        with patch("codeagent.cli._git_describe", return_value="v0-scaffold-0-g3ab0d58"):
            result = runner.invoke(main, ["--version"])
            assert result.exit_code == 0
            assert "0.1.0" in result.output
            assert "v0-scaffold-0-g3ab0d58" in result.output

    def test_info(self):
        runner = CliRunner()
        with patch("codeagent.cli._git_describe", return_value="v0-scaffold"):
            result = runner.invoke(main, ["info"])
            assert result.exit_code == 0
            assert "codeagent 0.1.0 (git: v0-scaffold)" in result.output

    def test_run_requires_prompt(self):
        result = CliRunner().invoke(main, ["run"])
        assert result.exit_code == 2
        assert "Missing option" in result.output

    def test_run_aborts_on_dirty_tree(self):
        runner = CliRunner()
        with patch("codeagent.cli._is_dirty", return_value=True):
            result = runner.invoke(main, ["run", "--prompt", "fix"])
            assert result.exit_code == 1
            assert "Refusing to run on a dirty working tree" in result.output

    def test_run_executes_episode_and_writes_trace(self, tmp_path: Path):
        trace = tmp_path / "run.jsonl"

        class FakeAdapter:
            def __init__(self, *args, **kwargs):
                self.kwargs = kwargs

            async def complete(self, messages):
                return ModelResponse(
                    content=(
                        '<tool_call>\n{"name": "submit", '
                        '"arguments": {"message": "done"}}\n</tool_call>'
                    ),
                    prompt_tokens=5,
                    completion_tokens=2,
                )

        runner = CliRunner()
        with patch("codeagent.cli.HttpModelAdapter", FakeAdapter):
            result = runner.invoke(
                main,
                [
                    "run",
                    "--prompt",
                    "fix the bug",
                    "--workspace",
                    str(tmp_path),
                    "--trace",
                    str(trace),
                    "--run-id",
                    "cli-run",
                    "--execution",
                    "host",
                ],
            )
        assert result.exit_code == 0, result.output
        assert "Stop reason: submitted" in result.output
        assert "Trace: " in result.output
        assert trace.exists()
        assert '"stop_reason":"submitted"' in trace.read_text(encoding="utf-8")

    def test_run_surfaces_client_error(self, tmp_path: Path):
        class FailingAdapter:
            def __init__(self, *args, **kwargs):
                pass

            async def complete(self, messages):
                raise OSError("server down")

        with patch("codeagent.cli.HttpModelAdapter", FailingAdapter):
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
                ],
            )
        assert result.exit_code == 1
        assert "ERROR: episode ended errored" in result.output

    def test_run_execution_auto_fails_closed_without_docker(self, tmp_path: Path):
        with patch(
            "codeagent.cli.make_executor",
            side_effect=ExecutionError("Docker is not available; refusing"),
        ):
            result = CliRunner().invoke(
                main,
                [
                    "run",
                    "--prompt",
                    "fix",
                    "--workspace",
                    str(tmp_path),
                    "--execution",
                    "auto",
                ],
            )
        assert result.exit_code == 1
        assert "Docker is not available" in result.output

    def test_replay_writes_trace_and_compares(self, tmp_path: Path):
        cassette = Cassette(run_id="recorded")
        record_response(
            cassette,
            ModelResponse(
                content=(
                    '<tool_call>\n{"name": "submit", '
                    '"arguments": {"message": "done"}}\n</tool_call>'
                ),
                prompt_tokens=3,
                completion_tokens=1,
            ),
        )
        cassette_path = tmp_path / "cassette.json"
        cassette.save(cassette_path)
        recorded_trace = tmp_path / "recorded.jsonl"
        replay_trace = tmp_path / "replay.jsonl"

        # Build the expected trace by replaying once, then compare a second replay.
        runner = CliRunner()
        first = runner.invoke(
            main,
            [
                "replay",
                "--cassette",
                str(cassette_path),
                "--workspace",
                str(tmp_path),
                "--trace",
                str(recorded_trace),
                "--run-id",
                "recorded",
            ],
        )
        assert first.exit_code == 0, first.output
        assert "Stop reason: submitted" in first.output

        second = runner.invoke(
            main,
            [
                "replay",
                "--cassette",
                str(cassette_path),
                "--workspace",
                str(tmp_path),
                "--trace",
                str(replay_trace),
                "--run-id",
                "recorded",
                "--compare",
                str(recorded_trace),
            ],
        )
        assert second.exit_code == 0, second.output
        assert "0 divergences" in second.output

    def test_replay_divergence_exits_nonzero(self, tmp_path: Path):
        cassette = Cassette(run_id="recorded")
        record_response(
            cassette,
            ModelResponse(
                content=(
                    '<tool_call>\n{"name": "submit", '
                    '"arguments": {"message": "done"}}\n</tool_call>'
                ),
                prompt_tokens=3,
                completion_tokens=1,
            ),
        )
        cassette_path = tmp_path / "cassette.json"
        cassette.save(cassette_path)
        other = tmp_path / "other.jsonl"
        with TraceWriter(other) as writer:
            writer.log("other", 0, EventKind.model_request, {"attempt": 0})

        result = CliRunner().invoke(
            main,
            [
                "replay",
                "--cassette",
                str(cassette_path),
                "--workspace",
                str(tmp_path),
                "--trace",
                str(tmp_path / "replay.jsonl"),
                "--compare",
                str(other),
            ],
        )
        assert result.exit_code == 1
        assert "divergence" in result.output
        assert "REPLAY DIVERGED" in result.output

    def test_view_trace_renders_markdown(self, tmp_path: Path):
        trace = tmp_path / "trace.jsonl"
        with TraceWriter(trace) as writer:
            writer.log("r", 0, EventKind.model_request, {"attempt": 0})
            writer.log(
                "r",
                0,
                EventKind.model_response,
                {"attempt": 0},
                prompt_tokens=10,
                completion_tokens=2,
            )
            writer.log(
                "r",
                1,
                EventKind.state_change,
                {
                    "from_state": "awaiting_model",
                    "to_state": "submitted",
                    "stop_reason": "submitted",
                },
            )
        output = tmp_path / "report.md"
        result = CliRunner().invoke(
            main,
            ["view-trace", "--trace", str(trace), "--output", str(output)],
        )
        assert result.exit_code == 0, result.output
        assert "Trace report written" in result.output
        text = output.read_text(encoding="utf-8")
        assert "# Trace report" in text
        assert "**Stop reason:** `submitted`" in text

    def test_git_describe_live(self):
        val = _git_describe()
        assert isinstance(val, str)
        assert len(val) > 0
        assert val != "unknown"

    def test_is_dirty_live(self):
        val = _is_dirty()
        assert isinstance(val, bool)

    def test_is_dirty_non_git_directory(self, tmp_path: Path):
        assert _is_dirty(tmp_path) is False

    def test_run_appends_result_row(self, tmp_path: Path):
        trace = tmp_path / "run.jsonl"
        db = tmp_path / "results.duckdb"

        class FakeAdapter:
            def __init__(self, *args, **kwargs):
                pass

            async def complete(self, messages):
                return ModelResponse(
                    content=(
                        '<tool_call>\n{"name": "submit", '
                        '"arguments": {"message": "done"}}\n</tool_call>'
                    ),
                    prompt_tokens=5,
                    completion_tokens=2,
                    cached_tokens=3,
                )

        with patch("codeagent.cli.HttpModelAdapter", FakeAdapter):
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
                    "--results-db",
                    str(db),
                    "--task-id",
                    "01-sum-first-n",
                    "--arm",
                    "gold",
                ],
            )
        assert result.exit_code == 0, result.output
        assert "ResultRow appended" in result.output
        from codeagent.store import ResultStore

        with ResultStore(db) as store:
            rows = store.rows()
            assert len(rows) == 1
            assert rows[0].task_id == "01-sum-first-n"
            assert rows[0].arm == "gold"
            assert rows[0].outcome == "pass"
            assert rows[0].prompt_tokens == 5
            assert rows[0].cached_tokens == 3
            assert rows[0].completion_tokens == 2

    def test_replay_appends_result_row(self, tmp_path: Path):
        cassette = Cassette(run_id="recorded")
        record_response(
            cassette,
            ModelResponse(
                content=(
                    '<tool_call>\n{"name": "submit", '
                    '"arguments": {"message": "done"}}\n</tool_call>'
                ),
                prompt_tokens=3,
                completion_tokens=1,
            ),
        )
        cassette_path = tmp_path / "cassette.json"
        cassette.save(cassette_path)
        db = tmp_path / "results.duckdb"
        result = CliRunner().invoke(
            main,
            [
                "replay",
                "--cassette",
                str(cassette_path),
                "--workspace",
                str(tmp_path),
                "--trace",
                str(tmp_path / "replay.jsonl"),
                "--results-db",
                str(db),
                "--task-id",
                "replay-task",
            ],
        )
        assert result.exit_code == 0, result.output
        from codeagent.store import ResultStore

        with ResultStore(db) as store:
            rows = store.rows()
            assert len(rows) == 1
            assert rows[0].task_id == "replay-task"
            assert rows[0].outcome == "pass"

    def test_run_errored_episode_still_appends_row(self, tmp_path: Path):
        class FailingAdapter:
            def __init__(self, *args, **kwargs):
                pass

            async def complete(self, messages):
                raise OSError("server down")

        db = tmp_path / "results.duckdb"
        with patch("codeagent.cli.HttpModelAdapter", FailingAdapter):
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
                    "--results-db",
                    str(db),
                ],
            )
        assert result.exit_code == 1
        from codeagent.store import ResultStore

        with ResultStore(db) as store:
            rows = store.rows()
            assert len(rows) == 1
            assert rows[0].outcome == "error"
            assert rows[0].stop_reason.value == "errored"
