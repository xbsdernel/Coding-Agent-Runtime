"""Statistical evaluation primitives (ISS-030).

Pure Python, seeded and deterministic so the GPU-free CI can validate
parity with hand-computed values:

- :func:`pass_at_k` — unbiased estimator over repeated samples per task:
  ``1 - C(n-c, k) / C(n, k)`` averaged across tasks.
- :func:`pass_pow_k` — reliability ``(c/n)**k`` averaged across tasks.
- :func:`cluster_bootstrap_ci` — percentile bootstrap that resamples
  *tasks* (clusters), not individual episodes, and is deterministic for a
  fixed seed.
- :func:`mcnemar_exact` — exact two-sided McNemar test for paired arms,
  conditioning on discordant pairs.
"""

from __future__ import annotations

import math
import random
from collections.abc import Callable, Sequence

from pydantic import BaseModel, ConfigDict, Field


def _validate_clusters(clusters: Sequence[Sequence[bool]]) -> list[list[bool]]:
    if not clusters:
        raise ValueError("clusters must not be empty")
    normalized: list[list[bool]] = []
    for i, cluster in enumerate(clusters):
        outcomes = [bool(value) for value in cluster]
        if not outcomes:
            raise ValueError(f"cluster {i} has no samples")
        normalized.append(outcomes)
    return normalized


def pass_at_k(clusters: Sequence[Sequence[bool]], k: int) -> float:
    """Unbiased ``pass@k`` averaged over tasks.

    For a task with ``n`` samples and ``c`` passing samples, the estimator
    is ``1 - C(n-c, k) / C(n, k)``: the probability that at least one of
    ``k`` draws without replacement passes. Tasks must have at least ``k``
    samples.
    """
    if k < 1:
        raise ValueError("k must be >= 1")
    normalized = _validate_clusters(clusters)
    per_task: list[float] = []
    for i, outcomes in enumerate(normalized):
        n = len(outcomes)
        if n < k:
            raise ValueError(f"cluster {i} has {n} samples, fewer than k={k}")
        c = sum(outcomes)
        per_task.append(1.0 - math.comb(n - c, k) / math.comb(n, k))
    return sum(per_task) / len(per_task)


def pass_pow_k(clusters: Sequence[Sequence[bool]], k: int) -> float:
    """Reliability ``pass^k`` averaged over tasks.

    For a task with ``n`` samples and ``c`` passing samples, the estimator
    is ``(c/n)**k``: the chance that ``k`` independent draws all pass.
    """
    if k < 1:
        raise ValueError("k must be >= 1")
    normalized = _validate_clusters(clusters)
    return sum((sum(o) / len(o)) ** k for o in normalized) / len(normalized)


def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated percentile of an already-sorted list."""
    if len(sorted_values) == 1:
        return sorted_values[0]
    position = q * (len(sorted_values) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return sorted_values[lower]
    weight = position - lower
    return sorted_values[lower] * (1.0 - weight) + sorted_values[upper] * weight


def cluster_bootstrap_ci(
    clusters: Sequence[Sequence[bool]],
    statistic: Callable[[Sequence[Sequence[bool]]], float] | None = None,
    *,
    n_boot: int = 2000,
    alpha: float = 0.05,
    seed: int = 0,
) -> tuple[float, float]:
    """Percentile bootstrap CI by resampling whole tasks with replacement.

    Resampling episodes instead of tasks ignores between-task variance and
    makes intervals too narrow. The result is deterministic for a fixed
    ``seed`` and is widened, if necessary, to contain the point estimate.
    """
    normalized = _validate_clusters(clusters)
    if n_boot < 1:
        raise ValueError("n_boot must be >= 1")
    if not 0.0 < alpha < 1.0:
        raise ValueError("alpha must be in (0, 1)")
    if statistic is None:
        statistic = lambda sample: pass_at_k(sample, 1)  # noqa: E731
    point = statistic(normalized)
    rng = random.Random(seed)
    count = len(normalized)
    estimates: list[float] = []
    for _ in range(n_boot):
        sample = [normalized[rng.randrange(count)] for _ in range(count)]
        estimates.append(statistic(sample))
    estimates.sort()
    lower = _percentile(estimates, alpha / 2.0)
    upper = _percentile(estimates, 1.0 - alpha / 2.0)
    return min(lower, point), max(upper, point)


class McNemarResult(BaseModel):
    """Exact two-sided McNemar test outcome for paired arms."""

    model_config = ConfigDict(extra="forbid")

    a_pass_b_fail: int = Field(..., ge=0, description="Discordant pairs: A pass, B fail.")
    a_fail_b_pass: int = Field(..., ge=0, description="Discordant pairs: A fail, B pass.")
    n_discordant: int = Field(..., ge=0)
    p_value: float = Field(..., ge=0.0, le=1.0)


def mcnemar_exact(a: Sequence[bool], b: Sequence[bool]) -> McNemarResult:
    """Exact two-sided McNemar p-value.

    Conditions on the discordant pairs and uses the binomial null
    ``X ~ Binomial(n, 0.5)``: ``p = 2 * P(X <= min(b01, b10))``, capped
    at 1.0. With no discordant pairs the null is not rejected (``p = 1``).
    """
    if len(a) != len(b):
        raise ValueError("paired samples must have equal length")
    b01 = sum(1 for left, right in zip(a, b, strict=True) if not left and right)
    b10 = sum(1 for left, right in zip(a, b, strict=True) if left and not right)
    n = b01 + b10
    if n == 0:
        p_value = 1.0
    else:
        tail = min(b01, b10)
        weight = sum(math.comb(n, i) for i in range(tail + 1)) / (2**n)
        p_value = min(1.0, 2.0 * weight)
    return McNemarResult(
        a_pass_b_fail=b10,
        a_fail_b_pass=b01,
        n_discordant=n,
        p_value=p_value,
    )
