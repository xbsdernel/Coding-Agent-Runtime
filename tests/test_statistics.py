"""Tests for ISS-030: statistical evaluation primitives."""

from __future__ import annotations

import pytest

from codeagent.stats import (
    cluster_bootstrap_ci,
    mcnemar_exact,
    pass_at_k,
    pass_pow_k,
)

# Three tasks with 4, 2 and 2 samples. Hand-computed values below.
CLUSTERS = [
    [True, True, False, False],  # n=4, c=2
    [True, False],  # n=2, c=1
    [False, False],  # n=2, c=0
]


def test_pass_at_k_matches_hand_computed_values():
    """pass@1 = 1/3 and pass@2 = 11/18 on the reference table."""
    assert pass_at_k(CLUSTERS, 1) == pytest.approx(1 / 3)
    # t1: 1 - C(2,2)/C(4,2) = 5/6; t2: 1.0; t3: 0.0
    assert pass_at_k(CLUSTERS, 2) == pytest.approx(11 / 18)


def test_pass_pow_k_matches_hand_computed_values():
    """pass^1 = 1/3 and pass^2 = 1/6 on the reference table."""
    assert pass_pow_k(CLUSTERS, 1) == pytest.approx(1 / 3)
    # (0.5)^2 = 0.25, (0.5)^2 = 0.25, (0.0)^2 = 0.0 -> mean 1/6
    assert pass_pow_k(CLUSTERS, 2) == pytest.approx(1 / 6)


def test_estimators_obey_bounds_and_monotonicity():
    """pass@k rises with k, pass^k falls with k, and both stay in [0, 1]."""
    for k in (1, 2):
        assert 0.0 <= pass_at_k(CLUSTERS, k) <= 1.0
        assert 0.0 <= pass_pow_k(CLUSTERS, k) <= 1.0
    assert pass_at_k(CLUSTERS, 1) <= pass_at_k(CLUSTERS, 2)
    assert pass_pow_k(CLUSTERS, 1) >= pass_pow_k(CLUSTERS, 2)


def test_all_fail_and_all_pass_edges():
    """All-zero and all-one clusters produce 0.0 and 1.0 exactly."""
    assert pass_at_k([[False, False, False]], 1) == 0.0
    assert pass_at_k([[True, True, True]], 3) == 1.0
    assert pass_pow_k([[False, False]], 2) == 0.0
    assert pass_pow_k([[True, True]], 2) == 1.0


def test_bootstrap_ci_is_deterministic_and_contains_point_estimate():
    """A fixed seed reproduces the interval; the interval brackets the point."""
    first = cluster_bootstrap_ci(CLUSTERS, seed=123, n_boot=500)
    second = cluster_bootstrap_ci(CLUSTERS, seed=123, n_boot=500)
    point = pass_at_k(CLUSTERS, 1)
    assert first == second
    lower, upper = first
    assert lower <= point <= upper
    assert lower <= upper


def test_bootstrap_ci_identical_tasks_has_zero_width():
    """Resampling identical tasks cannot create variance."""
    lower, upper = cluster_bootstrap_ci([[True], [True], [True]], seed=7, n_boot=200)
    assert lower == pytest.approx(1.0)
    assert upper == pytest.approx(1.0)


def test_bootstrap_ci_reflects_between_task_variance():
    """Mixed task outcomes yield a wider interval than identical ones."""
    mixed_lower, mixed_upper = cluster_bootstrap_ci(CLUSTERS, seed=11, n_boot=500)
    flat_lower, flat_upper = cluster_bootstrap_ci([[True], [True], [True]], seed=11, n_boot=500)
    assert (mixed_upper - mixed_lower) > (flat_upper - flat_lower)


def test_mcnemar_all_concordant_has_p_one():
    """With no discordant pairs the null is not rejected."""
    result = mcnemar_exact([True, False, True], [True, False, True])
    assert result.n_discordant == 0
    assert result.a_pass_b_fail == 0
    assert result.a_fail_b_pass == 0
    assert result.p_value == 1.0


def test_mcnemar_hand_computed_all_discordant():
    """10 vs 0 discordant pairs: p = 2/2^10 = 0.001953125."""
    a = [False] * 10
    b = [True] * 10
    result = mcnemar_exact(a, b)
    assert result.a_fail_b_pass == 10
    assert result.a_pass_b_fail == 0
    assert result.n_discordant == 10
    assert result.p_value == pytest.approx(2 / 2**10)


def test_mcnemar_hand_computed_3_vs_1():
    """3 vs 1: p = 2*(C(4,0)+C(4,1))/2^4 = 10/16 = 0.625."""
    a = [True, True, True, False]
    b = [False, False, False, True]
    result = mcnemar_exact(a, b)
    assert result.a_pass_b_fail == 3
    assert result.a_fail_b_pass == 1
    assert result.p_value == pytest.approx(0.625)


def test_mcnemar_5_vs_5_caps_at_one():
    """Symmetric discordant counts give a two-sided p of exactly 1.0."""
    a = [True] * 5 + [False] * 5
    b = [False] * 5 + [True] * 5
    result = mcnemar_exact(a, b)
    assert result.n_discordant == 10
    assert result.p_value == 1.0


def test_mcnemar_is_symmetric():
    """Swapping arms leaves the two-sided p-value unchanged."""
    a = [True, True, True, False, False]
    b = [False, True, True, True, False]
    assert mcnemar_exact(a, b).p_value == pytest.approx(mcnemar_exact(b, a).p_value)


def test_input_validation():
    """Invalid k, ragged empty clusters, and mismatched pairs are rejected."""
    with pytest.raises(ValueError, match="k must be"):
        pass_at_k(CLUSTERS, 0)
    with pytest.raises(ValueError, match="fewer than k"):
        pass_at_k([[True, False]], 3)
    with pytest.raises(ValueError, match="must not be empty"):
        pass_at_k([], 1)
    with pytest.raises(ValueError, match="no samples"):
        pass_pow_k([[]], 1)
    with pytest.raises(ValueError, match="equal length"):
        mcnemar_exact([True], [True, False])
    with pytest.raises(ValueError, match="n_boot"):
        cluster_bootstrap_ci(CLUSTERS, n_boot=0)
    with pytest.raises(ValueError, match="alpha"):
        cluster_bootstrap_ci(CLUSTERS, alpha=1.5)
