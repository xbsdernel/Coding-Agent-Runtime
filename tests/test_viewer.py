"""Tests for ISS-027: trace viewer v0 (step list, context length, Markdown/CLI)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from codeagent.schemas import EventKind, StopReason
from codeagent.trace import TraceWriter
from codeagent.viewer import load_trace, render_markdown


def write_sample_trace(path: Path, *, terminal: bool = True) -> Path:
    with TraceWriter(path) as w:
        w.log("run-77", 0, EventKind.model_request, {"attempt": 0})
        w.log(
            "run-77",
            0,
            EventKind.model_response,
            {"attempt": 0},
            prompt_tokens=100,
            completion_tokens=20,
            cached_tokens=80,
        )
        w.log("run-77", 0, EventKind.tool_call, {"tool": "view", "arguments": {}})
        w.log("run-77", 0, EventKind.tool_result, {"tool": "view", "is_error": False})
        w.log("run-77", 1, EventKind.model_request, {"attempt": 0})
        w.log(
            "run-77",
            1,
            EventKind.model_response,
            {"attempt": 0},
            prompt_tokens=150,
            completion_tokens=30,
            cached_tokens=120,
        )
        w.log("run-77", 1, EventKind.tool_call, {"tool": "edit", "arguments": {}})
        w.log("run-77", 1, EventKind.tool_result, {"tool": "edit", "is_error": True})
        w.log("run-77", 2, EventKind.model_request, {"attempt": 0})
        w.log(
            "run-77",
            2,
            EventKind.model_response,
            {"attempt": 0},
            prompt_tokens=180,
            completion_tokens=10,
        )
        if terminal:
            w.log(
                "run-77",
                2,
                EventKind.state_change,
                {
                    "from_state": "executing_tool",
                    "to_state": "submitted",
                    "stop_reason": "submitted",
                },
            )
    return path


def test_load_trace_step_rows_and_cumulative_context(tmp_path: Path):
    """One row per step with cumulative context length and tool counts."""
    view = load_trace(write_sample_trace(tmp_path / "trace.jsonl"))
    assert view.run_id == "run-77"
    assert view.stop_reason == StopReason.submitted
    assert [r.step for r in view.rows] == [0, 1, 2]
    # Cumulative prompt+completion: (100+20)=120, +180=300, +190=490.
    assert [r.context_tokens for r in view.rows] == [120, 300, 490]
    assert [r.tool_calls for r in view.rows] == [1, 1, 0]
    assert [r.tool_errors for r in view.rows] == [0, 1, 0]
    assert view.total_prompt_tokens == 430
    assert view.total_completion_tokens == 60
    assert view.total_cached_tokens == 200
    assert view.total_tool_calls == 2
    assert view.total_tool_errors == 1


def test_load_trace_truncated_is_unfinished(tmp_path: Path):
    """A trace without a terminal event is reported as unfinished."""
    view = load_trace(write_sample_trace(tmp_path / "partial.jsonl", terminal=False))
    assert view.stop_reason == StopReason.unfinished


def test_render_markdown_contains_summary_and_table(tmp_path: Path):
    """Markdown has the header, totals, and one table row per step."""
    markdown = render_markdown(load_trace(write_sample_trace(tmp_path / "t.jsonl")))
    assert markdown.startswith("# Trace report — `run-77`")
    assert "**Stop reason:** `submitted`" in markdown
    assert "**Steps:** 3" in markdown
    assert "| Step | Context tokens |" in markdown
    assert "| 2 | 490 | 180 | 10 | 0 | 0 | 0 |" in markdown
    assert markdown.count("\n| ") == 4  # header separator + 3 rows


def test_view_trace_cli_writes_output(tmp_path: Path):
    """The CLI renders a trace file to Markdown without network/GPU."""
    trace = write_sample_trace(tmp_path / "cli.jsonl")
    out = tmp_path / "report.md"
    script = Path(__file__).resolve().parent.parent / "scripts" / "view_trace.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--trace", str(trace), "--output", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Trace report written" in proc.stdout
    assert "| 1 | 300 |" in out.read_text(encoding="utf-8")
