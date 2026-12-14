"""Tests for ISS-038: cache-aware cost accounting."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from codeagent.adapters import HttpModelAdapter
from codeagent.agent_loop import AgentLoop, ModelResponse
from codeagent.chat_template import ChatMessage
from codeagent.client import AsyncChatClient
from codeagent.cost import CostRates
from codeagent.schemas import BudgetSpec, StopReason
from codeagent.tools import ToolExecutionResult
from codeagent.trace import TraceReader, TraceWriter


def test_estimate_no_cache_matches_flat_formula():
    rates = CostRates(input_per_1k=0.5, output_per_1k=1.5)
    assert rates.estimate(100, 20) == pytest.approx(0.08)
    assert rates.estimate(100, 20, cached_tokens=0) == pytest.approx(0.08)


def test_estimate_partial_cache_discounts_cached_portion():
    rates = CostRates(input_per_1k=1.0, cached_input_per_1k=0.1, output_per_1k=2.0)
    # 600 uncached *1.0 + 400 cached *0.1 + 100 output *2.0, all per 1k
    assert rates.estimate(1000, 100, cached_tokens=400) == pytest.approx(0.6 + 0.04 + 0.2)


def test_estimate_full_cache_and_clamping():
    rates = CostRates(input_per_1k=1.0, cached_input_per_1k=0.0, output_per_1k=0.0)
    assert rates.estimate(500, 0, cached_tokens=500) == 0.0
    # cached > prompt clamps to prompt, never negative
    assert rates.estimate(500, 0, cached_tokens=9999) == 0.0
    assert rates.estimate(500, 0, cached_tokens=-10) == pytest.approx(0.5)


def test_cached_rate_defaults_to_input_rate():
    rates = CostRates(input_per_1k=2.0)
    assert rates.effective_cached_per_1k == 2.0
    assert rates.estimate(1000, 0, cached_tokens=1000) == pytest.approx(2.0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"input_per_1k": -1.0},
        {"output_per_1k": -0.5},
        {"cached_input_per_1k": -1.0},
        {"input_per_1k": float("inf")},
        {"output_per_1k": float("nan")},
    ],
)
def test_invalid_rates_rejected(kwargs: dict[str, Any]):
    with pytest.raises(ValidationError):
        CostRates(**kwargs)


def _client(handler: Any) -> AsyncChatClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    return AsyncChatClient(base_url="http://test", client=http)


async def _adapter_response(usage: dict[str, Any], **rates_kwargs: Any) -> ModelResponse:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hi"}}],
                "usage": usage,
            },
        )

    client = _client(handler)
    adapter = HttpModelAdapter(client, "m", **rates_kwargs)
    try:
        return await adapter.complete([ChatMessage(role="user", content="go")])
    finally:
        await client.aclose()


async def test_adapter_openai_cached_shape():
    resp = await _adapter_response(
        {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "prompt_tokens_details": {"cached_tokens": 400},
        },
        cost_per_1k_prompt=1.0,
        cost_per_1k_cached_prompt=0.1,
        cost_per_1k_completion=2.0,
    )
    assert resp.cached_tokens == 400
    assert resp.cost_usd == pytest.approx(0.6 + 0.04 + 0.2)


async def test_adapter_deepseek_cached_shape():
    resp = await _adapter_response(
        {
            "prompt_tokens": 800,
            "completion_tokens": 50,
            "prompt_cache_hit_tokens": 800,
        },
        cost_rates=CostRates(input_per_1k=1.0, cached_input_per_1k=0.25, output_per_1k=1.0),
    )
    assert resp.cached_tokens == 800
    assert resp.cost_usd == pytest.approx(0.2 + 0.05)


async def test_adapter_cached_clamped_to_prompt():
    resp = await _adapter_response(
        {"prompt_tokens": 10, "completion_tokens": 0, "prompt_cache_hit_tokens": 999},
        cost_per_1k_prompt=1.0,
        cost_per_1k_cached_prompt=0.0,
    )
    assert resp.cached_tokens == 10
    assert resp.cost_usd == 0.0


async def test_adapter_legacy_flat_rates_unchanged_without_cache():
    resp = await _adapter_response(
        {"prompt_tokens": 100, "completion_tokens": 20},
        cost_per_1k_prompt=0.5,
        cost_per_1k_completion=1.5,
    )
    assert resp.cached_tokens == 0
    assert resp.cost_usd == pytest.approx(0.08)


class _Model:
    async def complete(self, messages: list[ChatMessage]) -> ModelResponse:
        content = '<tool_call>\n{"name": "submit", "arguments": {"message": "done"}}\n</tool_call>'
        return ModelResponse(
            content=content,
            prompt_tokens=100,
            completion_tokens=10,
            cached_tokens=60,
            cost_usd=0.01,
        )


class _Tools:
    def execute(self, tool_name: str, arguments: dict[str, Any]) -> ToolExecutionResult:
        return ToolExecutionResult(output=f"ok:{tool_name}")


async def test_agent_loop_accumulates_cached_tokens_and_traces(tmp_path: Path):
    trace_path = tmp_path / "trace.jsonl"
    writer = TraceWriter(trace_path)
    loop = AgentLoop(
        budget=BudgetSpec(max_steps=5, max_tokens=10_000, max_wallclock_s=600.0, max_cost_usd=5.0),
        model=_Model(),
        tools=_Tools(),
        trace_writer=writer,
        run_id="cache-run",
        model_retries=0,
        clock=lambda: 0.0,
    )
    with writer:
        result = await loop.run([ChatMessage(role="user", content="fix")])
    assert result.stop_reason == StopReason.submitted
    assert result.cached_tokens == 60
    events = TraceReader(trace_path).events()
    resp_events = [e for e in events if e.kind.value == "model_response"]
    assert resp_events and resp_events[0].cached_tokens == 60
    # json sanity: trace payload is serialisable
    json.dumps([e.model_dump(mode="json") for e in events])
