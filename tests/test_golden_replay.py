"""Golden-trace replay gate (ISS-040).

Replays the committed cassette in ``tests/golden/`` through the real
``CoreToolRegistry`` twice and asserts determinism plus the hand-written
expected summary. Changing a cassette entry must diverge.
"""

from __future__ import annotations

import json
from pathlib import Path

from codeagent.agent_loop import AgentLoop
from codeagent.chat_template import ChatMessage
from codeagent.replay import Cassette, ReplayModel, compare_traces
from codeagent.schemas import BudgetSpec, EventKind, StopReason, content_hash, stable_json
from codeagent.tools import CoreToolRegistry
from codeagent.trace import TraceReader, TraceWriter

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "a.py").write_text("x = 1\n", encoding="utf-8")
    return ws


async def _replay(cassette: Cassette, workspace: Path, trace_path: Path):
    writer = TraceWriter(trace_path)
    loop = AgentLoop(
        budget=BudgetSpec(max_steps=10, max_tokens=10_000, max_wallclock_s=600.0, max_cost_usd=5.0),
        model=ReplayModel(cassette),
        tools=CoreToolRegistry(workspace),
        trace_writer=writer,
        run_id="golden-v1",
        model_retries=0,
        clock=lambda: 0.0,
    )
    with writer:
        return await loop.run([ChatMessage(role="user", content="fix")])


async def test_golden_cassette_replays_deterministically(tmp_path: Path):
    cassette = Cassette.load(GOLDEN_DIR / "cassette.json")
    expected = json.loads((GOLDEN_DIR / "expected.json").read_text(encoding="utf-8"))
    ws = _workspace(tmp_path)

    first_path = tmp_path / "first.jsonl"
    first = await _replay(cassette, ws, first_path)
    second_path = tmp_path / "second.jsonl"
    second = await _replay(Cassette.load(GOLDEN_DIR / "cassette.json"), ws, second_path)

    assert first.stop_reason == second.stop_reason == StopReason(expected["stop_reason"])
    assert first.steps_used == expected["steps_used"]
    assert first.prompt_tokens == expected["prompt_tokens"]
    assert first.completion_tokens == expected["completion_tokens"]
    assert first.cached_tokens == expected["cached_tokens"]
    assert compare_traces(first_path, second_path) == []

    tool_calls = [
        e.payload["tool"] for e in TraceReader(first_path).events() if e.kind == EventKind.tool_call
    ]
    assert tool_calls == expected["tool_sequence"]


async def test_golden_tampered_entry_diverges(tmp_path: Path):
    cassette = Cassette.load(GOLDEN_DIR / "cassette.json")
    ws = _workspace(tmp_path)
    baseline_path = tmp_path / "baseline.jsonl"
    await _replay(cassette, ws, baseline_path)

    changed = Cassette.model_validate(cassette.model_dump())
    changed.entries[0].payload["content"] = (
        '<tool_call>\n{"name": "view", "arguments": {"path": "missing.py"}}\n</tool_call>'
    )
    changed.entries[0].content_hash = content_hash(stable_json(changed.entries[0].payload))

    changed_path = tmp_path / "changed.jsonl"
    await _replay(changed, ws, changed_path)
    assert compare_traces(baseline_path, changed_path) != []
