"""End-to-end tests for ISS-037: configurable tool parsing in AgentLoop."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from codeagent.agent_loop import AgentLoop, ModelResponse
from codeagent.chat_template import ChatMessage
from codeagent.schemas import BudgetSpec, EventKind, StopReason
from codeagent.tool_parser import ToolMode
from codeagent.tools import ToolExecutionResult
from codeagent.trace import TraceReader, TraceWriter


class RecordingModel:
    def __init__(self, contents: list[str]) -> None:
        self.contents = list(contents)
        self.received: list[list[ChatMessage]] = []

    async def complete(self, messages: list[ChatMessage]) -> ModelResponse:
        self.received.append([m.model_copy(deep=True) for m in messages])
        return ModelResponse(content=self.contents.pop(0), prompt_tokens=10, completion_tokens=5)


class FakeTools:
    def __init__(self) -> None:
        self.seen: list[tuple[str, dict[str, Any]]] = []

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> ToolExecutionResult:
        self.seen.append((tool_name, arguments))
        return ToolExecutionResult(output=f"ok:{tool_name}")


def make_loop(tmp_path: Path, contents: list[str], **kwargs: Any):
    trace_path = tmp_path / "trace.jsonl"
    writer = TraceWriter(trace_path)
    model = RecordingModel(contents)
    tools = FakeTools()
    loop = AgentLoop(
        budget=BudgetSpec(max_steps=10, max_tokens=10_000, max_wallclock_s=600.0, max_cost_usd=5.0),
        model=model,
        tools=tools,
        trace_writer=writer,
        run_id="parse-run",
        model_retries=0,
        clock=lambda: 0.0,
        **kwargs,
    )
    return loop, model, tools, trace_path


async def run_loop(loop: AgentLoop) -> Any:
    with loop.trace_writer:
        return await loop.run([ChatMessage(role="user", content="fix")])


def native(name: str, args: dict[str, Any]) -> str:
    return f'<tool_call>\n{{"name": "{name}", "arguments": {json.dumps(args)}}}\n</tool_call>'


async def test_native_mode_validates_and_executes(tmp_path: Path):
    loop, _, tools, trace_path = make_loop(
        tmp_path,
        [native("view", {"path": "a.py"}), native("submit", {"message": "done"})],
        tool_mode=ToolMode.NATIVE,
    )
    result = await run_loop(loop)
    assert result.stop_reason == StopReason.submitted
    assert [n for n, _ in tools.seen] == ["view", "submit"]
    calls = [e for e in TraceReader(trace_path).events() if e.kind == EventKind.tool_call]
    assert all(c.payload["valid"] is True for c in calls)


async def test_text_format_mode_drives_episode(tmp_path: Path):
    contents = [
        "Thought: inspect\nAction: view\nAction Input: " + json.dumps({"path": "a.py"}),
        "Action: submit\nAction Input: " + json.dumps({"message": "done"}),
    ]
    loop, _, tools, _ = make_loop(tmp_path, contents, tool_mode="text_format")
    result = await run_loop(loop)
    assert result.stop_reason == StopReason.submitted
    assert [n for n, _ in tools.seen] == ["view", "submit"]


async def test_guided_decoding_mode_drives_episode(tmp_path: Path):
    contents = [
        json.dumps({"name": "view", "arguments": {"path": "a.py"}}),
        json.dumps({"name": "submit", "arguments": {"message": "done"}}),
    ]
    loop, _, tools, _ = make_loop(tmp_path, contents, tool_mode="guided_decoding")
    result = await run_loop(loop)
    assert result.stop_reason == StopReason.submitted
    assert [n for n, _ in tools.seen] == ["view", "submit"]


async def test_schema_invalid_call_never_reaches_registry(tmp_path: Path):
    contents = [native("view", {}), native("submit", {"message": "done"})]
    loop, model, tools, trace_path = make_loop(tmp_path, contents, tool_mode=ToolMode.NATIVE)
    result = await run_loop(loop)
    assert result.stop_reason == StopReason.submitted
    assert [n for n, _ in tools.seen] == ["submit"]
    second = [m.content for m in model.received[1]]
    assert any("invalid tool call 'view'" in c for c in second)
    calls = [e for e in TraceReader(trace_path).events() if e.kind == EventKind.tool_call]
    assert calls[0].payload["valid"] is False
    assert "path" in str(calls[0].payload["parse_error"])


async def test_unknown_tool_rejected_before_registry(tmp_path: Path):
    contents = [native("explode", {}), native("submit", {})]
    loop, model, tools, _ = make_loop(tmp_path, contents, tool_mode="native")
    result = await run_loop(loop)
    assert result.stop_reason == StopReason.submitted
    assert [n for n, _ in tools.seen] == ["submit"]
    assert any("invalid tool call 'explode'" in m.content for m in model.received[1])


async def test_default_mode_preserves_legacy_missing_arg_behaviour(tmp_path: Path):
    """With tool_mode=None, a call missing args still reaches the registry."""
    contents = [native("view", {}), native("submit", {})]
    loop, _, tools, trace_path = make_loop(tmp_path, contents)
    result = await run_loop(loop)
    assert result.stop_reason == StopReason.submitted
    assert [n for n, _ in tools.seen] == ["view", "submit"]
    calls = [e for e in TraceReader(trace_path).events() if e.kind == EventKind.tool_call]
    assert all(c.payload["valid"] is True for c in calls)


async def test_repeated_invalid_calls_stall_as_tool_turns(tmp_path: Path):
    contents = [native("view", {})] * 4
    loop, _, tools, _ = make_loop(tmp_path, contents, tool_mode="native")
    result = await run_loop(loop)
    assert result.stop_reason == StopReason.stalled
    assert tools.seen == []
