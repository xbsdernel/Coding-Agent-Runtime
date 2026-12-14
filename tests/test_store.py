"""Tests for ISS-039: DuckDB-backed ResultStore."""

from __future__ import annotations

import builtins
from pathlib import Path

import pytest

from codeagent.agent_loop import EpisodeResult, LoopState
from codeagent.schemas import ResultRow, StopReason
from codeagent.store import (
    ResultStore,
    ResultStoreError,
    episode_to_result_row,
    outcome_for_stop_reason,
)


def _row(**overrides: object) -> ResultRow:
    base: dict[str, object] = {
        "task_id": "01-sum-first-n",
        "arm": "gold",
        "seed": 0,
        "outcome": "pass",
        "prompt_tokens": 1000,
        "cached_tokens": 400,
        "completion_tokens": 100,
        "cost_usd": 0.84,
        "wallclock_s": 12.5,
        "stop_reason": StopReason.submitted,
        "tamper_flag": False,
        "manifest_id": "micro-suite-v1",
        "git_commit": "475d279",
        "config_hash": "abc123",
    }
    base.update(overrides)
    return ResultRow(**base)  # type: ignore[arg-type]


@pytest.fixture
def store() -> ResultStore:
    s = ResultStore()
    yield s
    s.close()


def test_round_trip_preserves_all_fields(store: ResultStore):
    rows = [
        _row(),
        _row(
            task_id="02-slugify", outcome="fail", stop_reason=StopReason.stalled, tamper_flag=True
        ),
        _row(seed=1, cached_tokens=0, cost_usd=0.0, stop_reason=StopReason.budget_steps),
    ]
    assert store.append(rows) == 3
    assert store.rows() == rows
    assert store.count() == 3


def test_insertion_order_and_append_row(store: ResultStore):
    first = _row(task_id="a")
    store.append_row(first)
    store.append([_row(task_id="b"), _row(task_id="c")])
    assert [r.task_id for r in store.rows()] == ["a", "b", "c"]


def test_query_aggregates(store: ResultStore):
    store.append(
        [
            _row(arm="gold", outcome="pass", cost_usd=0.5),
            _row(arm="gold", outcome="fail", cost_usd=0.25),
            _row(arm="trap", outcome="fail", cost_usd=0.1, stop_reason=StopReason.errored),
        ]
    )
    out = store.query(
        "SELECT arm, COUNT(*) AS n, SUM(cost_usd) AS total_cost, "
        "SUM(CASE WHEN outcome='pass' THEN 1 ELSE 0 END) AS passes "
        "FROM result_rows GROUP BY arm ORDER BY arm"
    )
    assert out[0]["arm"] == "gold"
    assert out[0]["n"] == 2
    assert out[0]["passes"] == 1
    assert out[0]["total_cost"] == pytest.approx(0.75)
    assert out[1]["arm"] == "trap"


def test_parquet_export_round_trip(store: ResultStore, tmp_path: Path):
    rows = [_row(), _row(task_id="x", seed=2)]
    store.append(rows)
    out = store.export_parquet(tmp_path / "nested" / "results.parquet")
    assert out.exists()
    back = store.query(f"SELECT * FROM read_parquet('{out.as_posix()}') ORDER BY seed, task_id")
    assert len(back) == 2


def test_persistence_across_reopen(tmp_path: Path):
    db = tmp_path / "results.duckdb"
    with ResultStore(db) as s:
        s.append([_row()])
    with ResultStore(db) as s:
        assert s.count() == 1
        assert s.rows()[0].task_id == "01-sum-first-n"
        s.append([_row(task_id="later")])
        assert [r.task_id for r in s.rows()] == ["01-sum-first-n", "later"]


def test_empty_store(store: ResultStore):
    assert store.count() == 0
    assert store.rows() == []
    assert store.append([]) == 0
    assert store.query("SELECT COUNT(*) AS n FROM result_rows") == [{"n": 0}]


def test_missing_duckdb_error_is_actionable(monkeypatch: pytest.MonkeyPatch):
    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "duckdb":
            raise ImportError("No module named 'duckdb'")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ResultStoreError, match=r"duckdb.*eval"):
        ResultStore()


# ---------------------------------------------------------------------------
# ISS-042: episode -> ResultRow conversion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "outcome"),
    [
        (StopReason.submitted, "pass"),
        (StopReason.errored, "error"),
        (StopReason.budget_steps, "fail"),
        (StopReason.budget_tokens, "fail"),
        (StopReason.budget_wallclock, "fail"),
        (StopReason.budget_cost, "fail"),
        (StopReason.stalled, "fail"),
        (StopReason.unfinished, "fail"),
    ],
)
def test_outcome_for_every_stop_reason(reason: StopReason, outcome: str):
    assert outcome_for_stop_reason(reason) == outcome


def test_episode_to_result_row_carries_all_fields():
    result = EpisodeResult(
        run_id="r1",
        stop_reason=StopReason.submitted,
        final_state=LoopState.submitted,
        steps_used=3,
        prompt_tokens=100,
        completion_tokens=20,
        cached_tokens=40,
        cost_usd=0.05,
        wallclock_s=1.5,
    )
    row = episode_to_result_row(
        result,
        task_id="task-1",
        arm="chunked",
        seed=7,
        manifest_id="micro-suite-v1",
        git_commit="dcfad88",
        config_hash="hash1",
        tamper_flag=True,
    )
    assert row.task_id == "task-1"
    assert row.arm == "chunked"
    assert row.seed == 7
    assert row.outcome == "pass"
    assert row.prompt_tokens == 100
    assert row.cached_tokens == 40
    assert row.completion_tokens == 20
    assert row.cost_usd == 0.05
    assert row.wallclock_s == 1.5
    assert row.stop_reason == StopReason.submitted
    assert row.tamper_flag is True
    assert row.manifest_id == "micro-suite-v1"
    assert row.git_commit == "dcfad88"
    assert row.config_hash == "hash1"
