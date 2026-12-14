"""Cache-aware token cost model (ISS-038).

Providers bill prefix-cache hits at a discounted rate, so a flat
per-prompt-token price overstates the cost of long cached episodes.
:class:`CostRates` splits prompt tokens into cached/uncached portions and
prices each, while defaulting to the historical flat behaviour when no
cache rate is configured.
"""

from __future__ import annotations

import math

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = ["CostRates"]


class CostRates(BaseModel):
    """USD-per-1k-token prices for one model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_per_1k: float = Field(default=0.0, ge=0.0)
    cached_input_per_1k: float | None = Field(default=None, ge=0.0)
    output_per_1k: float = Field(default=0.0, ge=0.0)

    @model_validator(mode="after")
    def _finite(self) -> CostRates:
        for name in ("input_per_1k", "cached_input_per_1k", "output_per_1k"):
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                raise ValueError(f"{name} must be finite")
        return self

    @property
    def effective_cached_per_1k(self) -> float:
        """Cached rate, falling back to the full input rate."""
        return self.input_per_1k if self.cached_input_per_1k is None else self.cached_input_per_1k

    def estimate(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int = 0,
    ) -> float:
        """Estimate USD cost, clamping cached tokens to ``[0, prompt]``."""
        prompt = max(0, int(prompt_tokens))
        completion = max(0, int(completion_tokens))
        cached = max(0, min(int(cached_tokens), prompt))
        uncached = prompt - cached
        return (
            uncached / 1000.0 * self.input_per_1k
            + cached / 1000.0 * self.effective_cached_per_1k
            + completion / 1000.0 * self.output_per_1k
        )
