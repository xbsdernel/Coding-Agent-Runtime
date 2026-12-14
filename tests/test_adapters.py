"""Tests for ISS-034: HttpModelAdapter and cassette recording."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from codeagent.adapters import HttpModelAdapter
from codeagent.chat_template import ChatMessage
from codeagent.client import AsyncChatClient, ChatClientError
from codeagent.replay import Cassette, ReplayModel


def _client(handler: Any) -> AsyncChatClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")
    return AsyncChatClient(base_url="http://test", client=http)


async def test_adapter_builds_request_and_accounts_tokens_and_cost():
    """The request is deterministic and usage is converted to tokens/cost."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "resp-1",
                "choices": [{"message": {"role": "assistant", "content": "hello"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    client = _client(handler)
    adapter = HttpModelAdapter(
        client,
        "qwen-coder",
        temperature=0.2,
        max_tokens=64,
        cost_per_1k_prompt=0.5,
        cost_per_1k_completion=1.5,
    )
    try:
        response = await adapter.complete([ChatMessage(role="user", content="hi")])
    finally:
        await client.aclose()

    assert response.content == "hello"
    assert response.prompt_tokens == 100
    assert response.completion_tokens == 20
    assert response.cost_usd == pytest.approx(0.08)
    assert captured == {
        "model": "qwen-coder",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.2,
        "max_tokens": 64,
    }


async def test_adapter_records_cassette_that_replays_identically():
    """An optional cassette captures the response for deterministic replay."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "recorded"}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 3},
            },
        )

    cassette = Cassette(run_id="adapter-run")
    client = _client(handler)
    adapter = HttpModelAdapter(client, "m", cassette=cassette)
    try:
        response = await adapter.complete([ChatMessage(role="user", content="go")])
    finally:
        await client.aclose()

    assert len(cassette.entries) == 1
    entry = cassette.entries[0]
    assert entry.step == 0
    assert entry.payload["content"] == "recorded"
    replayed = await ReplayModel(cassette).complete([])
    assert replayed == response


async def test_adapter_rejects_malformed_response():
    """A response without choices raises a typed client error."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": []})

    client = _client(handler)
    adapter = HttpModelAdapter(client, "m")
    with pytest.raises(ChatClientError, match="Malformed"):
        await adapter.complete([ChatMessage(role="user", content="go")])
    await client.aclose()


async def test_adapter_omits_max_tokens_when_none():
    """max_tokens is only sent when configured."""
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}], "usage": {}})

    client = _client(handler)
    adapter = HttpModelAdapter(client, "m")
    try:
        response = await adapter.complete([ChatMessage(role="user", content="go")])
    finally:
        await client.aclose()
    assert "max_tokens" not in captured
    assert response.prompt_tokens == 0
    assert response.cost_usd == 0.0
