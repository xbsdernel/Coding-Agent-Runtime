"""Columnar result store for episode rows (ISS-039).

:class:`ResultStore` persists :class:`codeagent.schemas.ResultRow`
records in DuckDB (the ``eval`` extra) so multi-arm experiments can query
pass rates, token totals, and costs without re-reading JSONL traces.
Rows keep insertion order via an explicit ``seq`` column, and the whole
table can be exported to Parquet with DuckDB's native ``COPY``.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from codeagent.schemas import ResultRow, StopReason

if TYPE_CHECKING:
    from codeagent.agent_loop import EpisodeResult

__all__ = [
    "ResultStore",
    "ResultStoreError",
    "episode_to_result_row",
    "outcome_for_stop_reason",
]


class ResultStoreError(RuntimeError):
    """Raised when the result store cannot be used (e.g. duckdb missing)."""


_COLUMNS = (
    "task_id",
    "arm",
    "seed",
    "outcome",
    "prompt_tokens",
    "cached_tokens",
    "completion_tokens",
    "cost_usd",
    "wallclock_s",
    "stop_reason",
    "tamper_flag",
    "manifest_id",
    "git_commit",
    "config_hash",
    "schema_version",
)

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS result_rows (
    seq BIGINT PRIMARY KEY,
    task_id VARCHAR NOT NULL,
    arm VARCHAR NOT NULL,
    seed BIGINT NOT NULL,
    outcome VARCHAR NOT NULL,
    prompt_tokens BIGINT NOT NULL,
    cached_tokens BIGINT NOT NULL,
    completion_tokens BIGINT NOT NULL,
    cost_usd DOUBLE NOT NULL,
    wallclock_s DOUBLE NOT NULL,
    stop_reason VARCHAR NOT NULL,
    tamper_flag BOOLEAN NOT NULL,
    manifest_id VARCHAR NOT NULL,
    git_commit VARCHAR NOT NULL,
    config_hash VARCHAR NOT NULL,
    schema_version BIGINT NOT NULL
)
"""

_INSERT_SQL = (
    f"INSERT INTO result_rows (seq, {', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join(['?'] * (len(_COLUMNS) + 1))})"
)


def outcome_for_stop_reason(reason: StopReason) -> str:
    """Map an episode stop reason to a `ResultRow.outcome` value.

    ``submitted -> pass``, ``errored -> error``, everything else (budgets,
    stall, unfinished) ``-> fail``.
    """
    if reason == StopReason.submitted:
        return "pass"
    if reason == StopReason.errored:
        return "error"
    return "fail"


def episode_to_result_row(
    result: EpisodeResult,
    *,
    task_id: str,
    arm: str = "default",
    seed: int = 0,
    manifest_id: str = "manual",
    git_commit: str = "",
    config_hash: str = "",
    tamper_flag: bool = False,
) -> ResultRow:
    """Convert an `EpisodeResult` plus run metadata into a `ResultRow`."""
    return ResultRow(
        task_id=task_id,
        arm=arm,
        seed=seed,
        outcome=outcome_for_stop_reason(result.stop_reason),
        prompt_tokens=result.prompt_tokens,
        cached_tokens=result.cached_tokens,
        completion_tokens=result.completion_tokens,
        cost_usd=result.cost_usd,
        wallclock_s=result.wallclock_s,
        stop_reason=result.stop_reason,
        tamper_flag=tamper_flag,
        manifest_id=manifest_id,
        git_commit=git_commit,
        config_hash=config_hash,
    )


def _row_values(row: ResultRow) -> tuple[Any, ...]:
    return (
        row.task_id,
        row.arm,
        row.seed,
        row.outcome,
        row.prompt_tokens,
        row.cached_tokens,
        row.completion_tokens,
        row.cost_usd,
        row.wallclock_s,
        row.stop_reason.value,
        row.tamper_flag,
        row.manifest_id,
        row.git_commit,
        row.config_hash,
        row.schema_version,
    )


class ResultStore:
    """DuckDB-backed append/query store for :class:`ResultRow` records.

    Parameters
    ----------
    path:
        Database file path, or ``":memory:"`` for an ephemeral store.
    """

    def __init__(self, path: str | Path = ":memory:") -> None:
        try:
            import duckdb  # type: ignore[import-untyped]
        except ImportError as exc:  # pragma: no cover - exercised via monkeypatch
            raise ResultStoreError(
                "duckdb is required for ResultStore; install with "
                "`pip install -e .[eval]` (or .[dev] for tests)"
            ) from exc
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn: Any = duckdb.connect(self.path)
        self._conn.execute(_CREATE_SQL)

    # -- writes -----------------------------------------------------------

    def append_row(self, row: ResultRow) -> None:
        """Append a single validated row."""
        self.append([row])

    def append(self, rows: list[ResultRow]) -> int:
        """Append rows transactionally; returns the number appended."""
        if not rows:
            return 0
        validated = [ResultRow.model_validate(r.model_dump()) for r in rows]
        cursor = self._conn.cursor()
        try:
            cursor.execute("BEGIN TRANSACTION")
            next_seq = cursor.execute(
                "SELECT COALESCE(MAX(seq), -1) + 1 FROM result_rows"
            ).fetchone()[0]
            params = [(next_seq + i, *_row_values(r)) for i, r in enumerate(validated)]
            cursor.executemany(_INSERT_SQL, params)
            cursor.execute("COMMIT")
        except Exception:
            cursor.execute("ROLLBACK")
            raise
        return len(validated)

    # -- reads ------------------------------------------------------------

    def rows(self) -> list[ResultRow]:
        """Return all rows in insertion order."""
        records = self._conn.execute(
            f"SELECT {', '.join(_COLUMNS)} FROM result_rows ORDER BY seq"
        ).fetchall()
        return [ResultRow.model_validate(dict(zip(_COLUMNS, rec, strict=True))) for rec in records]

    def count(self) -> int:
        """Return the number of stored rows."""
        return int(self._conn.execute("SELECT COUNT(*) FROM result_rows").fetchone()[0])

    def query(self, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
        """Run a read query and return rows as dicts keyed by column name."""
        cursor = self._conn.execute(sql, params or [])
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, rec, strict=True)) for rec in cursor.fetchall()]

    def export_parquet(self, path: str | Path) -> Path:
        """Export all rows (insertion order) to a Parquet file."""
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        literal = str(out.resolve()).replace("'", "''")
        self._conn.execute(
            f"COPY (SELECT {', '.join(_COLUMNS)} FROM result_rows ORDER BY seq) "
            f"TO '{literal}' (FORMAT PARQUET)"
        )
        return out

    # -- lifecycle --------------------------------------------------------

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> ResultStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
