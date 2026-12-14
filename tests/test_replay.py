"""Tests for ISS-026: deterministic replay with cassettes and divergence reporting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from codeagent.agent_loop import AgentLoop, ModelResponse, stop_reason_for_trace
from codeagent.chat_template import ChatMessage
from codeagent.replay import (
    Cassette,
    RecordingModel,
    ReplayDivergenceError,
    ReplayModel,
    compare_traces,
)
from codeagent.schemas import BudgetSpec, EventKind, StopReason
from codeagent.tools import ToolExecutionResult
from codeagent.trace import TraceReader, TraceWriter


def call_content(name: str, arguments: dict) -> str:
    return f'<tool_call>\n{{"name": "{name}", "arguments": {json.dumps(arguments)}}}\n</tool_call>'


class ScriptedModel:
    def __init__(self, contents: list[str], tokens: int = 10) -> None:
        self.contents = list(contents)
        self.tokens = tokens

    async def complete(self, messages: list[ChatMessage]) -> ModelResponse:
        return ModelResponse(
            content=self.contents.pop(0),
            prompt_tokens=self.tokens,
            completion_tokens=self.tokens,
            cost_usd=0.001,
        )


class FakeTools:
    def execute(self, tool_name: str, arguments: dict) -> ToolExecutionResult:
        return ToolExecutionResult(output=f"ok:{tool_name}:{stable_args(arguments)}")


def stable_args(arguments: dict) -> str:
    return json.dumps(arguments, sort_keys=True)


SCRIPT = [
    call_content("view", {"path": "a.py"}),
    call_content("view", {"path": "b.py"}),
    call_content("submit", {"message": "done"}),
]


async def run_once(
    tmp_path: Path, content: list[str], *, record: bool = False
) -> tuple[Path, Cassette | None, StopReason]:
    trace_path = tmp_path / f"trace-{record}-{len(content)}.jsonl"
    writer = TraceWriter(trace_path)
    base_model = ScriptedModel(content)
    model = RecordingModel(base_model, run_id="run-1") if record else base_model
    loop = AgentLoop(
        budget=BudgetSpec(max_steps=10, max_tokens=10_000, max_wallclock_s=600.0, max_cost_usd=5.0),
        model=model,
        tools=FakeTools(),
        trace_writer=writer,
        run_id="run-1",
        clock=lambda: 0.0,
    )
    with writer:
        result = await loop.run([ChatMessage(role="user", content="fix")])
    cassette = model.cassette if isinstance(model, RecordingModel) else None
    return trace_path, cassette, result.stop_reason


async def test_record_then_replay_matches_stop_reason_and_hashes(tmp_path: Path):
    """A recorded run replays to the same stop reason and identical event hashes."""
    recorded_trace, cassette, recorded_reason = await run_once(tmp_path, SCRIPT, record=True)
    assert cassette is not None
    assert recorded_reason == StopReason.submitted

    replay_path = tmp_path / "replay.jsonl"
    writer = TraceWriter(replay_path)
    loop = AgentLoop(
        budget=BudgetSpec(max_steps=10, max_tokens=10_000, max_wallclock_s=600.0, max_cost_usd=5.0),
        model=ReplayModel(cassette),
        tools=FakeTools(),
        trace_writer=writer,
        run_id="run-1",
        clock=lambda: 0.0,
    )
    with writer:
        replay_result = await loop.run([ChatMessage(role="user", content="fix")])

    assert replay_result.stop_reason == recorded_reason == StopReason.submitted
    assert stop_reason_for_trace(replay_path) == StopReason.submitted
    assert compare_traces(recorded_trace, replay_path) == []

    # Cassette round-trips through disk deterministically.
    cassette_path = tmp_path / "cassette.json"
    cassette.save(cassette_path)
    loaded = Cassette.load(cassette_path)
    assert loaded == cassette
    assert cassette_path.read_text(encoding="utf-8").count('"step"') == len(SCRIPT)


async def test_tampered_cassette_entry_raises_divergence(tmp_path: Path):
    """Changing a recorded payload invalidates its hash and is rejected."""
    _, cassette, _ = await run_once(tmp_path, SCRIPT, record=True)
    assert cassette is not None
    cassette.entries[1].payload["content"] = call_content("view", {"path": "evil.py"})
    model = ReplayModel(cassette)
    await model.complete([])  # step 0 is still valid
    with pytest.raises(ReplayDivergenceError, match="content hash mismatch") as err:
        await model.complete([])
    assert err.value.step == 1


async def test_exhausted_cassette_raises_typed_error(tmp_path: Path):
    """Replaying more model turns than recorded raises ReplayDivergenceError."""
    _, cassette, _ = await run_once(tmp_path, SCRIPT, record=True)
    assert cassette is not None
    model = ReplayModel(cassette)
    for _ in range(len(SCRIPT)):
        await model.complete([])
    with pytest.raises(ReplayDivergenceError, match="cassette exhausted") as err:
        await model.complete([])
    assert err.value.step == len(SCRIPT)


async def test_deliberate_step_change_is_reported_not_silently_passed(tmp_path: Path):
    """A changed replay step yields a step-level divergence between traces."""
    recorded_trace, cassette, _ = await run_once(tmp_path, SCRIPT, record=True)
    assert cassette is not None
    # Deliberately change the action at step 1 on replay.
    changed = Cassette.model_validate(cassette.model_dump())
    changed.entries[1].payload["content"] = call_content("search", {"pattern": "x"})
    from codeagent.schemas import content_hash, stable_json

    changed.entries[1].content_hash = content_hash(stable_json(changed.entries[1].payload))

    replay_path = tmp_path / "changed.jsonl"
    writer = TraceWriter(replay_path)
    loop = AgentLoop(
        budget=BudgetSpec(max_steps=10, max_tokens=10_000, max_wallclock_s=600.0, max_cost_usd=5.0),
        model=ReplayModel(changed),
        tools=FakeTools(),
        trace_writer=writer,
        run_id="run-1",
        clock=lambda: 0.0,
    )
    with writer:
        await loop.run([ChatMessage(role="user", content="fix")])

    from codeagent.replay import compare_events

    divergences = compare_events(
        TraceReader(recorded_trace).events(), TraceReader(replay_path).events()
    )
    assert divergences, "a changed step must not replay silently"
    changed_steps = {
        TraceReader(replay_path).events()[d.index].step
        for d in divergences
        if d.index < len(TraceReader(replay_path).events())
    }
    assert any(s >= 1 for s in changed_steps)


def test_compare_events_reports_event_count_mismatch(tmp_path: Path):
    """Different trace lengths produce an event_count divergence."""
    a = tmp_path / "a.jsonl"
    b = tmp_path / "b.jsonl"
    with TraceWriter(a) as w:
        w.log("r", 0, EventKind.model_request, {"attempt": 0})
    with TraceWriter(b) as w:
        w.log("r", 0, EventKind.model_request, {"attempt": 0})
        w.log("r", 1, EventKind.model_response, {"attempt": 0})
    divergences = compare_traces(a, b)
    assert len(divergences) == 1
    assert divergences[0].field == "event_count"
