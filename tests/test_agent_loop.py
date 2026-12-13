"""Tests for ISS-024: agent-loop state machine with budget enforcement.

Table-driven tests use a scripted fake model and fake tools touching every
stop reason, plus the killed-halfway half: a partial trace with no
terminal event must be reported as ``unfinished``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from codeagent.agent_loop import AgentLoop, ModelResponse, stop_reason_for_trace
from codeagent.chat_template import ChatMessage
from codeagent.schemas import BudgetSpec, EventKind, StopReason
from codeagent.tools import ToolExecutionResult
from codeagent.trace import TraceReader, TraceWriter


def tool_call_content(name: str, arguments: dict[str, Any]) -> str:
    return f'<tool_call>\n{{"name": "{name}", "arguments": {json.dumps(arguments)}}}\n</tool_call>'


class FakeModel:
    """Scripted model adapter: pops responses/exceptions in order."""

    def __init__(self, script: list):
        self.script = list(script)
        self.calls = 0

    async def complete(self, messages: list[ChatMessage]) -> ModelResponse:
        self.calls += 1
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeTools:
    """Tool executor returning scripted results; may raise per tool name."""

    def __init__(self, results: dict[str, Any] | None = None, raising: set[str] | None = None):
        self.results = results or {}
        self.raising = raising or set()
        self.seen: list[tuple[str, dict]] = []

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> ToolExecutionResult:
        self.seen.append((tool_name, arguments))
        if tool_name in self.raising:
            raise RuntimeError(f"{tool_name} exploded")
        result = self.results.get(tool_name)
        if isinstance(result, ToolExecutionResult):
            return result
        return ToolExecutionResult(output=f"ok:{tool_name}")


def make_budget(**overrides) -> BudgetSpec:
    defaults = dict(max_steps=10, max_tokens=10_000, max_wallclock_s=600.0, max_cost_usd=5.0)
    defaults.update(overrides)
    return BudgetSpec(**defaults)


def initial_messages() -> list[ChatMessage]:
    return [ChatMessage(role="user", content="fix it")]


def run_loop(tmp_path: Path, model, tools, budget=None, clock=None, model_retries=2):
    trace_path = tmp_path / "trace.jsonl"
    writer = TraceWriter(trace_path)
    loop = AgentLoop(
        budget=budget or make_budget(),
        model=model,
        tools=tools,
        trace_writer=writer,
        run_id="run-1",
        model_retries=model_retries,
        clock=clock or (lambda: 0.0),
    )
    return loop, writer, trace_path


def terminal_reason(trace_path: Path) -> StopReason:
    events = TraceReader(trace_path).events()
    terminals = [
        e for e in events if e.kind == EventKind.state_change and "stop_reason" in e.payload
    ]
    assert len(terminals) == 1, "exactly one terminal stop event must be recorded"
    return StopReason(terminals[0].payload["stop_reason"])


# ---------------------------------------------------------------------------
# Table-driven stop-reason tests
# ---------------------------------------------------------------------------


def resp(name="view", args=None, **kw) -> ModelResponse:
    return ModelResponse(content=tool_call_content(name, args or {"path": "a.py"}), **kw)


@pytest.mark.parametrize(
    ("case", "script", "budget_kwargs", "expected"),
    [
        (
            "submitted",
            [resp("view"), resp("submit", {"message": "done"})],
            {},
            StopReason.submitted,
        ),
        (
            "budget_steps",
            [resp("view"), resp("view"), resp("view")],
            {"max_steps": 2},
            StopReason.budget_steps,
        ),
        (
            "budget_tokens",
            [resp("view", prompt_tokens=600, completion_tokens=400)],  # 1000 >= 1000
            {"max_tokens": 1000},
            StopReason.budget_tokens,
        ),
        (
            "budget_cost",
            [resp("view", cost_usd=6.0)],
            {"max_cost_usd": 5.0},
            StopReason.budget_cost,
        ),
        (
            "errored",
            [RuntimeError("down"), RuntimeError("down"), RuntimeError("down")],
            {"model_retries": 2},
            StopReason.errored,
        ),
    ],
)
async def test_stop_reasons_table(tmp_path, case, script, budget_kwargs, expected):
    """Each scripted scenario ends with its own recorded stop reason."""
    model = FakeModel(script)
    tools = FakeTools()
    retries = budget_kwargs.pop("model_retries", 2)
    loop, writer, trace_path = run_loop(
        tmp_path, model, tools, budget=make_budget(**budget_kwargs), model_retries=retries
    )
    with writer:
        result = await loop.run(initial_messages())
    assert result.stop_reason == expected
    assert terminal_reason(trace_path) == expected
    assert stop_reason_for_trace(trace_path) == expected


async def test_budget_wallclock(tmp_path):
    """Wall-clock budget stops the episode with its own reason."""
    now = [0.0]

    class ClockAdvancingModel(FakeModel):
        async def complete(self, messages):
            now[0] += 100.0
            return await super().complete(messages)

    model = ClockAdvancingModel([resp("view"), resp("view")])
    loop, writer, trace_path = run_loop(
        tmp_path,
        model,
        FakeTools(),
        budget=make_budget(max_wallclock_s=50.0),
        clock=lambda: now[0],
    )
    with writer:
        result = await loop.run(initial_messages())
    assert result.stop_reason == StopReason.budget_wallclock
    assert terminal_reason(trace_path) == StopReason.budget_wallclock


async def test_model_error_retried_then_succeeds(tmp_path):
    """A transient model error is retried and the episode can still submit."""
    model = FakeModel([RuntimeError("flaky"), resp("submit", {"message": "done"})])
    loop, writer, trace_path = run_loop(tmp_path, model, FakeTools())
    with writer:
        result = await loop.run(initial_messages())
    assert result.stop_reason == StopReason.submitted
    assert model.calls == 2
    events = TraceReader(trace_path).events()
    errors = [e for e in events if e.kind == EventKind.error]
    assert len(errors) == 1


async def test_tool_exception_becomes_observation(tmp_path):
    """A raising tool yields an error observation and the loop continues."""
    model = FakeModel([resp("explode"), resp("submit", {"message": "done"})])
    tools = FakeTools(raising={"explode"})
    loop, writer, trace_path = run_loop(tmp_path, model, tools)
    with writer:
        result = await loop.run(initial_messages())
    assert result.stop_reason == StopReason.submitted
    events = TraceReader(trace_path).events()
    tool_results = [e for e in events if e.kind == EventKind.tool_result]
    assert tool_results[0].payload["is_error"] is True
    assert "explode" in tool_results[0].payload["output"]


async def test_state_transitions_traced(tmp_path):
    """Happy path traces awaiting_model <-> executing_tool then submitted."""
    model = FakeModel([resp("view"), resp("submit", {"message": "done"})])
    loop, writer, trace_path = run_loop(tmp_path, model, FakeTools())
    with writer:
        result = await loop.run(initial_messages())
    assert result.final_state.value == "submitted"
    assert result.steps_used == 2
    events = TraceReader(trace_path).events()
    transitions = [
        (e.payload.get("from_state"), e.payload.get("to_state"))
        for e in events
        if e.kind == EventKind.state_change
    ]
    assert ("awaiting_model", "executing_tool") in transitions
    assert ("executing_tool", "awaiting_model") in transitions
    assert ("executing_tool", "submitted") in transitions


# ---------------------------------------------------------------------------
# Killed halfway -> unfinished
# ---------------------------------------------------------------------------


async def test_killed_halfway_leaves_unfinished_parseable_trace(tmp_path):
    """A BaseException mid-run propagates; trace parses and reads unfinished."""

    class KillerTools(FakeTools):
        def execute(self, tool_name, arguments):
            raise KeyboardInterrupt

    model = FakeModel([resp("view"), resp("submit", {"message": "x"})])
    loop, writer, trace_path = run_loop(tmp_path, model, KillerTools())
    with writer, pytest.raises(KeyboardInterrupt):
        await loop.run(initial_messages())
    writer.close()
    # Trace is fully parseable and has no terminal stop event.
    events = TraceReader(trace_path).events()
    assert events, "partial trace must contain the events written before the kill"
    assert stop_reason_for_trace(trace_path) == StopReason.unfinished


def test_stop_reason_for_trace_reads_terminal_event(tmp_path):
    """A manually written finished trace reports its recorded reason."""
    trace_path = tmp_path / "done.jsonl"
    with TraceWriter(trace_path) as writer:
        writer.log("r", 0, EventKind.model_request, {"attempt": 0})
        writer.log(
            "r",
            0,
            EventKind.state_change,
            {"from_state": "awaiting_model", "to_state": "submitted", "stop_reason": "submitted"},
        )
    assert stop_reason_for_trace(trace_path) == StopReason.submitted
