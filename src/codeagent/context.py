"""Cache-aware context policies (ISS-028).

Three deterministic policies over a conversation history:

- ``full_history`` — append-only; never masks anything.
- ``rolling_masking`` — keeps the last *k* tool observations verbatim and
  replaces older ones with stable placeholders. The prefix changes on every
  new observation, so it trades cache locality for a bounded context.
- ``chunked_masking`` — masks sealed chunks of *N* observations. Within a
  chunk the prompt prefix stays byte-identical (new messages are only
  appended); at each chunk boundary the previous chunk is masked once,
  which is the only point where the prefix changes. This is the
  cache-preserving alternative to rolling masking.

Placeholders are deterministic (``"[observation masked: step N]"``) and
identify the masked step, so re-rendering the same history always yields
the same prompt. ``context_savings`` quantifies the token saving of a
policy against full history for a report.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field

from codeagent.chat_template import ChatMessage, apply_chat_template, tokenize_chatml


class ContextPolicy(StrEnum):
    """Supported context policies."""

    full_history = "full_history"
    rolling_masking = "rolling_masking"
    chunked_masking = "chunked_masking"


def mask_placeholder(step: int) -> str:
    """Deterministic placeholder identifying the masked step."""
    return f"[observation masked: step {step}]"


def _observation_ordinals(messages: list[ChatMessage]) -> dict[int, int]:
    """Map message index -> 0-based observation ordinal for tool messages."""
    ordinals: dict[int, int] = {}
    for i, msg in enumerate(messages):
        if msg.role == "tool":
            ordinals[i] = len(ordinals)
    return ordinals


def _message_step(messages: list[ChatMessage], index: int) -> int:
    """Step number of a message = number of assistant turns before it."""
    return sum(1 for m in messages[:index] if m.role == "assistant")


def apply_context_policy(
    messages: list[ChatMessage],
    policy: ContextPolicy | str = ContextPolicy.full_history,
    *,
    keep_last: int = 3,
    chunk_size: int = 4,
) -> list[ChatMessage]:
    """Return a new message list with the policy applied.

    Input messages are never mutated; masking replaces ``content`` with
    :func:`mask_placeholder` and drops ``tool_calls``/``name`` payloads.
    """
    policy = ContextPolicy(policy)
    if keep_last < 0:
        raise ValueError("keep_last must be >= 0")
    if chunk_size < 2:
        raise ValueError("chunk_size must be >= 2")
    result = [m.model_copy(deep=True) for m in messages]
    if policy == ContextPolicy.full_history:
        return result

    ordinals = _observation_ordinals(messages)
    total = len(ordinals)
    if policy == ContextPolicy.rolling_masking:
        keep_from = max(0, total - keep_last)
        to_mask = {i for i, ordn in ordinals.items() if ordn < keep_from}
    else:  # chunked_masking: mask all fully sealed chunks, keep current chunk intact
        sealed = (total // chunk_size) * chunk_size
        to_mask = {i for i, ordn in ordinals.items() if ordn < sealed}

    for i in sorted(to_mask):
        result[i] = ChatMessage(
            role="tool",
            name=messages[i].name,
            content=mask_placeholder(_message_step(messages, i)),
            tool_call_id=messages[i].tool_call_id,
        )
    return result


def rendered_prompt(messages: list[ChatMessage]) -> str:
    """Render messages without a generation prompt (stable prefix form)."""
    return apply_chat_template(
        cast("list[ChatMessage | dict[str, Any]]", messages), add_generation_prompt=False
    )


def context_tokens(messages: list[ChatMessage]) -> int:
    """Token count of the rendered prompt."""
    return len(tokenize_chatml(rendered_prompt(messages)))


def prefix_is_stable(earlier: list[ChatMessage], later: list[ChatMessage]) -> bool:
    """True when the rendered ``later`` prompt starts with ``earlier`` verbatim."""
    e = rendered_prompt(earlier)
    t = rendered_prompt(later)
    return t.startswith(e)


class ContextSavings(BaseModel):
    """Token comparison of one policy against full history."""

    model_config = ConfigDict(extra="forbid")

    policy: ContextPolicy
    full_tokens: int = Field(..., ge=0)
    policy_tokens: int = Field(..., ge=0)
    savings_ratio: float = Field(
        ..., ge=0.0, le=1.0, description="1 - policy_tokens/full_tokens (0 for full history)."
    )


def context_savings(
    messages: list[ChatMessage],
    policy: ContextPolicy | str,
    *,
    keep_last: int = 3,
    chunk_size: int = 4,
) -> ContextSavings:
    """Quantify the token saving of ``policy`` against full history."""
    full = context_tokens(messages)
    policy = ContextPolicy(policy)
    masked = context_tokens(
        apply_context_policy(messages, policy, keep_last=keep_last, chunk_size=chunk_size)
    )
    ratio = 0.0 if full == 0 else max(0.0, 1.0 - masked / full)
    return ContextSavings(
        policy=policy, full_tokens=full, policy_tokens=masked, savings_ratio=round(ratio, 4)
    )
