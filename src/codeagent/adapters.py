"""HTTP model adapter bridging AsyncChatClient to the agent loop (ISS-034).

:class:`HttpModelAdapter` implements the loop's ``ModelAdapter`` protocol
with a chat-completions request, normalises usage/cost accounting, and
optionally records every response into a :class:`codeagent.replay.Cassette`
so a live run can be replayed deterministically later.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from codeagent.agent_loop import ModelResponse
from codeagent.client import AsyncChatClient, ChatClientError
from codeagent.replay import Cassette, record_response

if TYPE_CHECKING:
    from codeagent.chat_template import ChatMessage


class HttpModelAdapter:
    """``ModelAdapter`` backed by a chat-completions HTTP endpoint."""

    def __init__(
        self,
        client: AsyncChatClient,
        model: str,
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        cost_per_1k_prompt: float = 0.0,
        cost_per_1k_completion: float = 0.0,
        cassette: Cassette | None = None,
    ) -> None:
        if not model:
            raise ValueError("model must not be empty")
        if temperature < 0.0:
            raise ValueError("temperature must be >= 0")
        self.client = client
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self.cost_per_1k_prompt = cost_per_1k_prompt
        self.cost_per_1k_completion = cost_per_1k_completion
        self.cassette = cassette

    def _request(self, messages: list[ChatMessage]) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.model,
            "messages": [m.model_dump(exclude_none=True) for m in messages],
            "temperature": self.temperature,
        }
        if self.max_tokens is not None:
            request["max_tokens"] = self.max_tokens
        return request

    async def complete(self, messages: list[ChatMessage]) -> ModelResponse:
        """Send one chat-completion request and normalise the response."""
        data = await self.client.post_chat_completion(self._request(messages))
        try:
            content = data["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ChatClientError(f"Malformed chat-completion response: {exc}") from exc
        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        cost_usd = (
            prompt_tokens / 1000.0 * self.cost_per_1k_prompt
            + completion_tokens / 1000.0 * self.cost_per_1k_completion
        )
        response = ModelResponse(
            content=str(content),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
        )
        if self.cassette is not None:
            record_response(self.cassette, response)
        return response
