"""Deterministic replay with cassettes and divergence reporting (ISS-026).

A *cassette* records the model responses of one agent run in order. Replaying
the cassette through :class:`codeagent.agent_loop.AgentLoop` with a
:class:`ReplayModel` makes the run deterministic and GPU-free, so CI can
regression-test loop behaviour.

Replay is strict:

- an exhausted cassette raises :class:`ReplayDivergenceError`;
- a tampered entry (content hash no longer matches its payload) raises
  :class:`ReplayDivergenceError` at the offending step;
- :func:`compare_events` reports step-level divergences between two traces
  (for example a recorded trace and its replay) instead of silently passing.
"""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from codeagent.agent_loop import ModelAdapter, ModelResponse
from codeagent.schemas import TraceEvent, content_hash, stable_json

if TYPE_CHECKING:
    from codeagent.chat_template import ChatMessage


class ReplayDivergenceError(RuntimeError):
    """Raised when a cassette cannot be replayed faithfully."""

    def __init__(self, message: str, *, step: int | None = None) -> None:
        self.step = step
        super().__init__(message if step is None else f"step {step}: {message}")


class CassetteEntry(BaseModel):
    """One recorded model response."""

    model_config = ConfigDict(extra="forbid")

    step: int = Field(..., ge=0)
    payload: dict[str, Any] = Field(..., description="ModelResponse fields.")
    content_hash: str = Field(..., description="SHA-256 of the stable-JSON payload.")


class Cassette(BaseModel):
    """Ordered recording of one run's model responses."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    entries: list[CassetteEntry] = Field(default_factory=list)

    def save(self, path: Path | str) -> None:
        """Write the cassette as deterministic JSON."""
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(self.model_dump_json(indent=2) + "\n", encoding="utf-8")

    @classmethod
    def load(cls, path: Path | str) -> Cassette:
        """Read a cassette from JSON."""
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))


class RecordingModel:
    """Model adapter wrapper that records every response into a cassette."""

    def __init__(self, model: ModelAdapter, run_id: str) -> None:
        self._model = model
        self.cassette = Cassette(run_id=run_id)

    async def complete(self, messages: list[ChatMessage]) -> ModelResponse:
        response = await self._model.complete(messages)
        record_response(self.cassette, response)
        return response


def record_response(cassette: Cassette, response: ModelResponse) -> CassetteEntry:
    """Append one response to ``cassette`` with a content hash."""
    payload = asdict(response)
    entry = CassetteEntry(
        step=len(cassette.entries),
        payload=payload,
        content_hash=content_hash(stable_json(payload)),
    )
    cassette.entries.append(entry)
    return entry


class ReplayModel:
    """Model adapter that replays recorded responses instead of calling a model."""

    def __init__(self, cassette: Cassette) -> None:
        self.cassette = cassette
        self._index = 0

    @property
    def remaining(self) -> int:
        return len(self.cassette.entries) - self._index

    async def complete(self, messages: list[ChatMessage]) -> ModelResponse:
        if self._index >= len(self.cassette.entries):
            raise ReplayDivergenceError(
                f"cassette exhausted after {len(self.cassette.entries)} responses",
                step=self._index,
            )
        entry = self.cassette.entries[self._index]
        expected = content_hash(stable_json(entry.payload))
        if entry.content_hash != expected:
            raise ReplayDivergenceError(
                f"cassette entry content hash mismatch ({entry.content_hash} != {expected})",
                step=entry.step,
            )
        if entry.step != self._index:
            raise ReplayDivergenceError(
                f"out-of-order cassette entry (expected step {self._index})",
                step=entry.step,
            )
        self._index += 1
        return ModelResponse(
            content=str(entry.payload.get("content", "")),
            prompt_tokens=int(entry.payload.get("prompt_tokens", 0)),
            completion_tokens=int(entry.payload.get("completion_tokens", 0)),
            cached_tokens=int(entry.payload.get("cached_tokens", 0)),
            cost_usd=float(entry.payload.get("cost_usd", 0.0)),
        )


class Divergence(BaseModel):
    """One step-level difference between two traces."""

    model_config = ConfigDict(extra="forbid")

    index: int = Field(..., ge=0, description="Zero-based event index.")
    field: str
    expected: str
    actual: str


def compare_events(expected: list[TraceEvent], actual: list[TraceEvent]) -> list[Divergence]:
    """Compare two traces on (step, kind, content_hash); return divergences."""
    divergences: list[Divergence] = []
    for i, (exp, act) in enumerate(zip(expected, actual, strict=False)):
        for field in ("step", "kind", "content_hash"):
            exp_val = str(getattr(exp, field))
            act_val = str(getattr(act, field))
            if exp_val != act_val:
                divergences.append(
                    Divergence(index=i, field=field, expected=exp_val, actual=act_val)
                )
    if len(expected) != len(actual):
        divergences.append(
            Divergence(
                index=min(len(expected), len(actual)),
                field="event_count",
                expected=str(len(expected)),
                actual=str(len(actual)),
            )
        )
    return divergences


def compare_traces(expected_path: Path | str, actual_path: Path | str) -> list[Divergence]:
    """Compare two trace files written by :class:`codeagent.trace.TraceWriter`."""
    from codeagent.trace import TraceReader

    return compare_events(TraceReader(expected_path).events(), TraceReader(actual_path).events())
