"""Tests for ISS-028: cache-aware context policies (full / rolling / chunked masking)."""

from __future__ import annotations

import pytest

from codeagent.chat_template import ChatMessage
from codeagent.context import (
    ContextPolicy,
    apply_context_policy,
    context_savings,
    context_tokens,
    mask_placeholder,
    prefix_is_stable,
    rendered_prompt,
)


def history(observations: int) -> list[ChatMessage]:
    """System + user, then alternating assistant tool call and tool observation."""
    messages = [
        ChatMessage(role="system", content="You are an agent."),
        ChatMessage(role="user", content="Fix the bug."),
    ]
    for i in range(observations):
        messages.append(
            ChatMessage(
                role="assistant",
                content="working",
                tool_calls=[{"name": "view", "arguments": {"path": f"f{i}.py"}}],
            )
        )
        messages.append(
            ChatMessage(
                role="tool",
                name="view",
                tool_call_id=f"call-{i}",
                content=f"observation number {i} " + ("word " * 40),
            )
        )
    return messages


def test_full_history_is_identity_copy():
    messages = history(5)
    out = apply_context_policy(messages, ContextPolicy.full_history)
    assert [m.model_dump() for m in out] == [m.model_dump() for m in messages]
    assert out is not messages


def test_rolling_keeps_last_k_and_masks_older_with_step_placeholders():
    messages = history(6)
    out = apply_context_policy(messages, ContextPolicy.rolling_masking, keep_last=2)
    tool_contents = [m.content for m in out if m.role == "tool"]
    assert tool_contents[0].startswith("[observation masked: step")
    assert tool_contents[3] == mask_placeholder(4)
    # Last two observations remain verbatim.
    assert tool_contents[4].startswith("observation number 4")
    assert tool_contents[5].startswith("observation number 5")
    # Original input is not mutated.
    assert "observation number 0" in messages[3].content


def test_rolling_masking_breaks_prefix_at_next_step():
    base = history(4)
    masked = apply_context_policy(base, ContextPolicy.rolling_masking, keep_last=2)
    next_turn = base + [
        ChatMessage(role="assistant", content="next"),
        ChatMessage(role="tool", name="view", content="observation number 4"),
    ]
    masked_next = apply_context_policy(next_turn, ContextPolicy.rolling_masking, keep_last=2)
    assert not prefix_is_stable(masked, masked_next), "rolling masking should change the prefix"


def test_chunked_masking_keeps_prefix_stable_within_chunk():
    chunk = 4
    for size in range(1, chunk - 1):
        earlier = apply_context_policy(
            history(size), ContextPolicy.chunked_masking, chunk_size=chunk
        )
        later = apply_context_policy(
            history(size + 1), ContextPolicy.chunked_masking, chunk_size=chunk
        )
        assert prefix_is_stable(earlier, later), f"prefix changed inside chunk at size {size}"


def test_chunked_masking_changes_prefix_exactly_at_boundary():
    chunk = 3
    inside = apply_context_policy(
        history(chunk - 1), ContextPolicy.chunked_masking, chunk_size=chunk
    )
    boundary = apply_context_policy(history(chunk), ContextPolicy.chunked_masking, chunk_size=chunk)
    assert not prefix_is_stable(inside, boundary), "sealing a chunk must change the prefix"
    sealed = [m.content for m in boundary if m.role == "tool"]
    assert all(c.startswith("[observation masked") for c in sealed)


def test_policies_are_deterministic():
    messages = history(7)
    for policy in ContextPolicy:
        first = rendered_prompt(apply_context_policy(messages, policy, keep_last=2, chunk_size=3))
        second = rendered_prompt(apply_context_policy(messages, policy, keep_last=2, chunk_size=3))
        assert first == second, policy


def test_context_savings_report_shows_reduction():
    messages = history(10)
    full = context_savings(messages, ContextPolicy.full_history)
    rolling = context_savings(messages, ContextPolicy.rolling_masking, keep_last=2)
    chunked = context_savings(messages, ContextPolicy.chunked_masking, chunk_size=3)
    assert full.savings_ratio == 0.0
    assert rolling.policy_tokens < full.full_tokens
    assert chunked.policy_tokens < full.full_tokens
    assert 0.0 < rolling.savings_ratio < 1.0
    assert context_tokens(apply_context_policy(messages, ContextPolicy.full_history)) == (
        full.full_tokens
    )


def test_invalid_parameters_rejected():
    with pytest.raises(ValueError, match="keep_last"):
        apply_context_policy(history(1), ContextPolicy.rolling_masking, keep_last=-1)
    with pytest.raises(ValueError, match="chunk_size"):
        apply_context_policy(history(1), ContextPolicy.chunked_masking, chunk_size=1)
