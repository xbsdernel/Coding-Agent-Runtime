"""Tests for ISS-025: stall detection rule.

Covers the three detector patterns at unit level and the loop-level
acceptance criteria: same edit repeated 3 times stalls, oscillating
A<->B edits stall, and the warning event precedes the stop event.
"""

from __future__ import annotations

import json
from pathlib import Path

from codeagent.agent_loop import AgentLoop, ModelResponse
from codeagent.chat_template import ChatMessage
from codeagent.schemas import BudgetSpec, EventKind, StopReason
from codeagent.stall import StallDetector, StallKind
from codeagent.tools import ToolExecutionResult
from codeagent.trace import TraceReader, TraceWriter


def edit_content(old: str, new: str) -> str:
    args = {"path": "a.py", "old_str": old, "new_str": new}
    return f'<tool_call>\n{{"name": "edit", "arguments": {json.dumps(args)}}}\n</tool_call>'


class ScriptedModel:
    def __init__(self, contents: list[str]):
        self.contents = list(contents)
        self.calls = 0

    async def complete(self, messages: list[ChatMessage]) -> ModelResponse:
        self.calls += 1
        return ModelResponse(content=self.contents.pop(0))


class OkTools:
    def execute(self, tool_name: str, arguments: dict) -> ToolExecutionResult:
        return ToolExecutionResult(output="ok")


def make_loop(tmp_path: Path, contents: list[str], **budget_overrides):
    budget = BudgetSpec(
        max_steps=50,
        max_tokens=100_000,
        max_wallclock_s=600.0,
        max_cost_usd=5.0,
        **budget_overrides,
    )
    trace_path = tmp_path / "trace.jsonl"
    writer = TraceWriter(trace_path)
    loop = AgentLoop(
        budget=budget,
        model=ScriptedModel(contents),
        tools=OkTools(),
        trace_writer=writer,
        run_id="stall-run",
        clock=lambda: 0.0,
    )
    return loop, writer, trace_path


def warning_and_stop_indices(trace_path: Path) -> tuple[int, int]:
    events = TraceReader(trace_path).events()
    warn_idx = next(
        i
        for i, e in enumerate(events)
        if e.kind == EventKind.error and e.payload.get("warning") == "stall_detected"
    )
    stop_idx = next(
        i
        for i, e in enumerate(events)
        if e.kind == EventKind.state_change and e.payload.get("stop_reason") == "stalled"
    )
    assert warn_idx < stop_idx, "warning must appear in trace before the stop event"
    return warn_idx, stop_idx


# ---------------------------------------------------------------------------
# Detector unit tests
# ---------------------------------------------------------------------------


def test_detector_repeated_action_warns_once():
    det = StallDetector(window=3)
    assert det.observe("edit", {"old_str": "a"}) is None
    assert det.observe("edit", {"old_str": "a"}) is None
    first = det.observe("edit", {"old_str": "a"})
    assert first is not None and first.kind == StallKind.repeated_action
    assert first.should_warn is True
    again = det.observe("edit", {"old_str": "a"})
    assert again is not None and again.should_warn is False  # warn once only


def test_detector_oscillation():
    det = StallDetector(window=3)
    assert det.observe("edit", {"new_str": "A"}) is None
    assert det.observe("edit", {"new_str": "B"}) is None
    assert det.observe("edit", {"new_str": "A"}) is None
    hit = det.observe("edit", {"new_str": "B"})
    assert hit is not None and hit.kind == StallKind.oscillating_actions


def test_detector_no_file_changes_only_for_mutating_actions():
    det = StallDetector(window=3)
    # Non-mutating actions (changed=None) never advance the streak.
    for i in range(5):
        assert det.observe("view", {"path": f"f{i}.py"}, changed=None) is None
    det2 = StallDetector(window=3)
    assert det2.observe("edit", {"old_str": "x"}, changed=False) is None
    assert det2.observe("view", {"path": "a.py"}, changed=None) is None
    assert det2.observe("edit", {"old_str": "y"}, changed=False) is None
    hit = det2.observe("edit", {"old_str": "z"}, changed=False)
    assert hit is not None and hit.kind == StallKind.no_file_changes
    # A change resets the streak.
    det3 = StallDetector(window=3)
    det3.observe("edit", {"old_str": "x"}, changed=False)
    det3.observe("edit", {"old_str": "x"}, changed=True)
    assert det3.observe("edit", {"old_str": "y"}, changed=False) is None


def test_detector_distinct_actions_do_not_stall():
    det = StallDetector(window=3)
    for i in range(6):
        assert det.observe("view", {"path": f"f{i}.py"}) is None


# ---------------------------------------------------------------------------
# Loop integration (acceptance criteria)
# ---------------------------------------------------------------------------


async def test_same_edit_three_times_stalls_with_warning_first(tmp_path):
    contents = [edit_content("a", "b")] * 6
    loop, writer, trace_path = make_loop(tmp_path, contents)
    with writer:
        result = await loop.run([ChatMessage(role="user", content="fix")])
    assert result.stop_reason == StopReason.stalled
    assert result.final_state.value == "stalled"
    assert result.steps_used == 3
    warning_and_stop_indices(trace_path)


async def test_text_only_turns_stall_instead_of_burning_budget(tmp_path):
    """Consecutive prose responses (even distinct prose) end ``stalled``."""
    contents = ["I am thinking.", "Still reasoning.", "Maybe another approach.", "unused"]
    loop, writer, trace_path = make_loop(tmp_path, contents)
    with writer:
        result = await loop.run([ChatMessage(role="user", content="fix")])
    assert result.stop_reason == StopReason.stalled
    assert result.steps_used == 3
    warning_and_stop_indices(trace_path)
    events = TraceReader(trace_path).events()
    warn = next(e for e in events if e.payload.get("warning") == "stall_detected")
    assert warn.payload["stall_kind"] == "repeated_action"


async def test_single_text_turn_then_actions_does_not_stall(tmp_path):
    """One narrative turn followed by productive tool calls is allowed."""
    contents = [
        "Let me inspect the repository.",
        '<tool_call>\n{"name": "submit", "arguments": {"message": "done"}}\n</tool_call>',
    ]
    loop, writer, trace_path = make_loop(tmp_path, contents)
    with writer:
        result = await loop.run([ChatMessage(role="user", content="fix")])
    assert result.stop_reason == StopReason.submitted
    events = TraceReader(trace_path).events()
    assert not any(e.payload.get("warning") == "stall_detected" for e in events)


async def test_oscillating_edits_stall(tmp_path):
    contents = [
        edit_content("A", "B"),
        edit_content("B", "A"),
        edit_content("A", "B"),
        edit_content("B", "A"),
        edit_content("A", "B"),
    ]
    loop, writer, trace_path = make_loop(tmp_path, contents)
    with writer:
        result = await loop.run([ChatMessage(role="user", content="fix")])
    assert result.stop_reason == StopReason.stalled
    assert result.steps_used == 4
    warning_and_stop_indices(trace_path)
    events = TraceReader(trace_path).events()
    warn = next(e for e in events if e.payload.get("warning") == "stall_detected")
    assert warn.payload["stall_kind"] == "oscillating_actions"


async def test_stall_warning_emitted_exactly_once(tmp_path):
    contents = [edit_content("a", "b")] * 6
    loop, writer, trace_path = make_loop(tmp_path, contents)
    with writer:
        await loop.run([ChatMessage(role="user", content="fix")])
    events = TraceReader(trace_path).events()
    warnings = [e for e in events if e.payload.get("warning") == "stall_detected"]
    assert len(warnings) == 1


async def test_stall_stop_immediately_policy_has_no_warning(tmp_path):
    contents = [edit_content("a", "b")] * 6
    loop, writer, trace_path = make_loop(tmp_path, contents, stall_action="stop_immediately")
    with writer:
        result = await loop.run([ChatMessage(role="user", content="fix")])
    assert result.stop_reason == StopReason.stalled
    events = TraceReader(trace_path).events()
    assert not any(e.payload.get("warning") == "stall_detected" for e in events), (
        "stop_immediately must not emit the warning"
    )


async def test_varied_edits_do_not_stall(tmp_path):
    contents = [edit_content(f"old{i}", f"new{i}") for i in range(4)] + [
        '<tool_call>\n{"name": "submit", "arguments": {"message": "done"}}\n</tool_call>'
    ]
    loop, writer, trace_path = make_loop(tmp_path, contents)
    with writer:
        result = await loop.run([ChatMessage(role="user", content="fix")])
    assert result.stop_reason == StopReason.submitted
