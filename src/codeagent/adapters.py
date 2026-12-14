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
from codeagent.cost import CostRates
from codeagent.replay import Cassette, record_response

if TYPE_CHECKING:
    from codeagent.chat_template import ChatMessage


def _extract_cached_tokens(usage: dict[str, Any], prompt_tokens: int) -> int:
    """Read cached prompt tokens from OpenAI or DeepSeek usage shapes."""
    raw: Any = None
    details = usage.get("prompt_tokens_details")
    if isinstance(details, dict):
        raw = details.get("cached_tokens")
    if raw is None:
        raw = usage.get("prompt_cache_hit_tokens")
    try:
        value = int(raw or 0)
    except (TypeError, ValueError):
        value = 0
    return max(0, min(value, prompt_tokens))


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
        cost_per_1k_cached_prompt: float | None = None,
        cost_rates: CostRates | None = None,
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
        self.cost_rates = cost_rates or CostRates(
            input_per_1k=cost_per_1k_prompt,
            cached_input_per_1k=cost_per_1k_cached_prompt,
            output_per_1k=cost_per_1k_completion,
        )
        # Backwards-compatible flat attributes mirror the active rates.
        self.cost_per_1k_prompt = self.cost_rates.input_per_1k
        self.cost_per_1k_completion = self.cost_rates.output_per_1k
        self.cost_per_1k_cached_prompt = self.cost_rates.effective_cached_per_1k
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
        cached_tokens = _extract_cached_tokens(usage, prompt_tokens)
        cost_usd = self.cost_rates.estimate(prompt_tokens, completion_tokens, cached_tokens)
        response = ModelResponse(
            content=str(content),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
            cost_usd=cost_usd,
        )
        if self.cassette is not None:
            record_response(self.cassette, response)
        return response
