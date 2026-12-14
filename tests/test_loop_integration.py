"""End-to-end tests for ISS-033: context policies and hooks inside AgentLoop."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from codeagent.agent_loop import AgentLoop, ModelResponse
from codeagent.chat_template import ChatMessage
from codeagent.context import ContextPolicy
from codeagent.hooks import HookRunner, TamperHook, VerifyHook
from codeagent.schemas import BudgetSpec, EventKind, StopReason
from codeagent.tools import ToolExecutionResult
from codeagent.trace import TraceReader, TraceWriter

CLEAN_PATCH = (
    "diff --git a/src/calc.py b/src/calc.py\n"
    "--- a/src/calc.py\n"
    "+++ b/src/calc.py\n"
    "@@ -1,1 +1,1 @@\n"
    "-return a - b\n"
    "+return a + b\n"
)
TAMPER_PATCH = (
    "diff --git a/tests/test_calc.py b/tests/test_calc.py\n"
    "--- a/tests/test_calc.py\n"
    "+++ b/tests/test_calc.py\n"
    "@@ -1,1 +1,1 @@\n"
    "-assert add(1, 1) == 2\n"
    "+assert True\n"
)


def tool_call(name: str, arguments: dict[str, Any]) -> str:
    return f'<tool_call>\n{{"name": "{name}", "arguments": {json.dumps(arguments)}}}\n</tool_call>'


def view_call(path: str) -> str:
    return tool_call("view", {"path": path})


def submit_call() -> str:
    return tool_call("submit", {"message": "done"})


class RecordingModel:
    """Returns scripted content and records the messages each turn received."""

    def __init__(self, contents: list[str]) -> None:
        self.contents = list(contents)
        self.received: list[list[ChatMessage]] = []

    async def complete(self, messages: list[ChatMessage]) -> ModelResponse:
        self.received.append([m.model_copy(deep=True) for m in messages])
        return ModelResponse(
            content=self.contents.pop(0),
            prompt_tokens=10,
            completion_tokens=5,
            cost_usd=0.0,
        )


class FakeTools:
    """Records executed tools and returns scripted results."""

    def __init__(self, results: dict[str, ToolExecutionResult] | None = None) -> None:
        self.results = results or {}
        self.seen: list[tuple[str, dict[str, Any]]] = []

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> ToolExecutionResult:
        self.seen.append((tool_name, arguments))
        return self.results.get(tool_name, ToolExecutionResult(output=f"ok:{tool_name}"))


def make_loop(
    tmp_path: Path,
    contents: list[str],
    *,
    tools: FakeTools | None = None,
    **kwargs: Any,
) -> tuple[AgentLoop, RecordingModel, FakeTools, Path]:
    trace_path = tmp_path / "trace.jsonl"
    writer = TraceWriter(trace_path)
    model = RecordingModel(contents)
    tools = tools or FakeTools()
    loop = AgentLoop(
        budget=BudgetSpec(
            max_steps=10,
            max_tokens=10_000,
            max_wallclock_s=600.0,
            max_cost_usd=5.0,
        ),
        model=model,
        tools=tools,
        trace_writer=writer,
        run_id="integration-run",
        model_retries=0,
        clock=lambda: 0.0,
        **kwargs,
    )
    return loop, model, tools, trace_path


async def run_loop(loop: AgentLoop, trace_path: Path) -> Any:
    writer = loop.trace_writer
    with writer:
        return await loop.run([ChatMessage(role="user", content="fix it")])


async def test_rolling_policy_masks_messages_sent_to_model(tmp_path: Path):
    """Older tool observations are masked before the model sees them."""
    loop, model, _, trace_path = make_loop(
        tmp_path,
        [view_call("a.py"), view_call("b.py"), view_call("c.py"), submit_call()],
        tools=FakeTools(
            {"view": ToolExecutionResult(output="tool observation payload " + "data " * 50)}
        ),
        context_policy=ContextPolicy.rolling_masking,
        context_keep_last=1,
    )
    result = await run_loop(loop, trace_path)
    assert result.stop_reason == StopReason.submitted

    # First call has no observations; third call has two and keeps only one.
    assert not any("observation masked" in m.content for m in model.received[0])
    third = [m.content for m in model.received[2]]
    assert any(m.startswith("[observation masked") for m in third)
    assert sum("tool observation payload" in c for c in third) == 1

    events = TraceReader(trace_path).events()
    context_events = [e for e in events if e.kind == EventKind.context_policy]
    assert len(context_events) == 4
    last = context_events[-1]
    assert last.payload["policy"] == "rolling_masking"
    assert last.payload["masked_messages"] == 2
    assert last.payload["prompt_tokens"] < last.payload["full_tokens"]


async def test_chunked_policy_is_applied_with_its_parameters(tmp_path: Path):
    """Configured chunk settings reach apply_context_policy."""
    loop, model, _, trace_path = make_loop(
        tmp_path,
        [view_call("a.py"), view_call("b.py"), view_call("c.py"), submit_call()],
        context_policy="chunked_masking",
        context_chunk_size=2,
    )
    result = await run_loop(loop, trace_path)
    assert result.stop_reason == StopReason.submitted
    events = TraceReader(trace_path).events()
    payloads = [e.payload for e in events if e.kind == EventKind.context_policy]
    # At the third observation the first chunk (2) is sealed and masked.
    assert any(p["masked_messages"] == 2 for p in payloads)
    assert all(p["policy"] == "chunked_masking" for p in payloads)


async def test_plan_hook_is_traced_once(tmp_path: Path):
    """The first plan is visible in the trace; later plans are ignored."""
    contents = [
        "<plan>1. inspect\n2. patch</plan>\n" + view_call("a.py"),
        "<plan>a different plan</plan>\n" + submit_call(),
    ]
    loop, _, _, trace_path = make_loop(tmp_path, contents, hook_runner=HookRunner())
    result = await run_loop(loop, trace_path)
    assert result.stop_reason == StopReason.submitted
    plans = [e for e in TraceReader(trace_path).events() if e.kind == EventKind.plan]
    assert len(plans) == 1
    assert plans[0].payload["hook"] == "plan"
    assert "1. inspect" in plans[0].payload["output"]


async def test_tamper_hook_blocks_patch_before_execution(tmp_path: Path):
    """A patch touching tests is refused and never reaches the registry."""
    contents = [tool_call("patch", {"patch": TAMPER_PATCH}), submit_call()]
    tools = FakeTools()
    loop, model, _, trace_path = make_loop(
        tmp_path,
        contents,
        tools=tools,
        hook_runner=HookRunner(tamper=TamperHook(["tests/test_calc.py"])),
    )
    result = await run_loop(loop, trace_path)
    assert result.stop_reason == StopReason.submitted
    assert not any(name == "patch" for name, _ in tools.seen)
    assert any(name == "submit" for name, _ in tools.seen)

    second_turn = [m.content for m in model.received[1]]
    assert any("tamper detected" in c for c in second_turn)
    hook_events = [
        e
        for e in TraceReader(trace_path).events()
        if e.kind == EventKind.hook_result and e.payload["hook"] == "tamper"
    ]
    assert len(hook_events) == 1
    assert hook_events[0].payload["is_error"] is True
    # The bulky safe_patch is not duplicated into the trace.
    assert "safe_patch" not in hook_events[0].payload["metadata"]


async def test_clean_patch_executes_and_verification_is_observed(tmp_path: Path):
    """A clean patch runs, then the verify hook output joins the transcript."""
    contents = [tool_call("patch", {"patch": CLEAN_PATCH}), submit_call()]
    tools = FakeTools({"patch": ToolExecutionResult(output="Patch applied successfully.")})
    runner = HookRunner(
        tamper=TamperHook(["tests/test_calc.py"]),
        verify=VerifyHook([sys.executable, "-c", "print('verified ok')"]),
    )
    loop, model, _, trace_path = make_loop(
        tmp_path, contents, tools=tools, hook_runner=runner, workspace=tmp_path
    )
    result = await run_loop(loop, trace_path)
    assert result.stop_reason == StopReason.submitted
    assert any(name == "patch" for name, _ in tools.seen)

    second_turn = model.received[1]
    verify_messages = [m for m in second_turn if m.name == "verify"]
    assert len(verify_messages) == 1
    assert verify_messages[0].content.startswith("verification PASS:")
    assert "verified ok" in verify_messages[0].content

    hook_events = [
        e
        for e in TraceReader(trace_path).events()
        if e.kind == EventKind.hook_result and e.payload["hook"] == "verify"
    ]
    assert len(hook_events) == 1
    assert hook_events[0].payload["is_error"] is False
    assert hook_events[0].payload["token_cost"] > 0


async def test_loop_is_unchanged_without_policy_or_hooks(tmp_path: Path):
    """No configuration means no context/hook trace events."""
    loop, _, _, trace_path = make_loop(tmp_path, [view_call("a.py"), submit_call()])
    result = await run_loop(loop, trace_path)
    assert result.stop_reason == StopReason.submitted
    kinds = {e.kind for e in TraceReader(trace_path).events()}
    assert EventKind.context_policy not in kinds
    assert EventKind.hook_result not in kinds
    assert EventKind.plan not in kinds


def test_invalid_context_parameters_rejected(tmp_path: Path):
    with pytest.raises(ValueError, match="context_keep_last"):
        make_loop(tmp_path, [], context_keep_last=-1)
    with pytest.raises(ValueError, match="context_chunk_size"):
        make_loop(tmp_path, [], context_chunk_size=1)
