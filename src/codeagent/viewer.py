"""Trace viewer v0: step list, context length, and Markdown rendering (ISS-027).

Loads an append-only JSONL trace (``codeagent.trace.TraceWriter`` output)
into one row per model step, with:

- cumulative context length (prompt + completion tokens) at the end of
  each step — the number that matters for KV-cache size and cost;
- cached-token counts, durations, and tool call/error counts;
- the recorded stop reason (``unfinished`` when the trace was truncated).

``render_markdown`` produces a self-contained report usable in PRs and
``scripts/view_trace.py`` renders any trace file from the CLI with no
network or GPU access.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from codeagent.agent_loop import stop_reason_for_trace
from codeagent.schemas import EventKind, StopReason, TraceEvent
from codeagent.trace import TraceReader


class StepRow(BaseModel):
    """Aggregated metrics for one agent step."""

    model_config = ConfigDict(extra="forbid")

    step: int = Field(..., ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    cached_tokens: int = Field(default=0, ge=0)
    context_tokens: int = Field(
        ..., ge=0, description="Cumulative prompt+completion tokens through this step."
    )
    duration_ms: float = Field(default=0.0, ge=0.0)
    tool_calls: int = Field(default=0, ge=0)
    tool_errors: int = Field(default=0, ge=0)
    kinds: list[str] = Field(default_factory=list)


class TraceView(BaseModel):
    """Parsed trace: per-step rows plus run-level totals."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    stop_reason: StopReason
    rows: list[StepRow] = Field(default_factory=list)
    total_prompt_tokens: int = Field(default=0, ge=0)
    total_completion_tokens: int = Field(default=0, ge=0)
    total_cached_tokens: int = Field(default=0, ge=0)
    total_tool_calls: int = Field(default=0, ge=0)
    total_tool_errors: int = Field(default=0, ge=0)


def _aggregate(events: list[TraceEvent]) -> tuple[list[StepRow], int, int, int, int, int]:
    rows: list[StepRow] = []
    prompt_total = completion_total = cached_total = calls = errors = 0
    for event in events:
        prompt_total += event.prompt_tokens
        completion_total += event.completion_tokens
        cached_total += event.cached_tokens
        if event.kind == EventKind.tool_call:
            calls += 1
        if event.kind == EventKind.tool_result and event.payload.get("is_error") is True:
            errors += 1
        if rows and rows[-1].step == event.step:
            row = rows[-1]
            row.prompt_tokens += event.prompt_tokens
            row.completion_tokens += event.completion_tokens
            row.cached_tokens += event.cached_tokens
            row.duration_ms += event.duration_ms
            row.kinds.append(event.kind.value)
        else:
            row = StepRow(
                step=event.step,
                prompt_tokens=event.prompt_tokens,
                completion_tokens=event.completion_tokens,
                cached_tokens=event.cached_tokens,
                context_tokens=0,
                duration_ms=event.duration_ms,
                kinds=[event.kind.value],
            )
            rows.append(row)
        if event.kind == EventKind.tool_call:
            row.tool_calls += 1
        if event.kind == EventKind.tool_result and event.payload.get("is_error") is True:
            row.tool_errors += 1
    running = 0
    for row in rows:
        running += row.prompt_tokens + row.completion_tokens
        row.context_tokens = running
    return rows, prompt_total, completion_total, cached_total, calls, errors


def load_trace(path: Path | str) -> TraceView:
    """Load a trace file into a :class:`TraceView`."""
    events = TraceReader(path).events()
    if not events:
        raise ValueError(f"Trace file is empty: {path}")
    rows, prompt, completion, cached, calls, errors = _aggregate(events)
    return TraceView(
        run_id=events[0].run_id,
        stop_reason=stop_reason_for_trace(path),
        rows=rows,
        total_prompt_tokens=prompt,
        total_completion_tokens=completion,
        total_cached_tokens=cached,
        total_tool_calls=calls,
        total_tool_errors=errors,
    )


def render_markdown(view: TraceView) -> str:
    """Render a trace view as a Markdown report with a per-step table."""
    lines = [
        f"# Trace report — `{view.run_id}`",
        "",
        f"- **Stop reason:** `{view.stop_reason.value}`",
        f"- **Steps:** {len(view.rows)}",
        f"- **Tokens:** prompt {view.total_prompt_tokens}, "
        f"completion {view.total_completion_tokens}, cached {view.total_cached_tokens}",
        f"- **Tool calls:** {view.total_tool_calls} ({view.total_tool_errors} errors)",
        "",
        "| Step | Context tokens | Prompt | Completion | Cached | Tools | Errors |",
        "|-----:|---------------:|-------:|-----------:|-------:|------:|-------:|",
    ]
    for row in view.rows:
        lines.append(
            f"| {row.step} | {row.context_tokens} | {row.prompt_tokens} | "
            f"{row.completion_tokens} | {row.cached_tokens} | {row.tool_calls} | "
            f"{row.tool_errors} |"
        )
    return "\n".join(lines) + "\n"
