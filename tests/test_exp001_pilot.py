"""Smoke test for EXP-001 pilot driver (ISS-045): mock live + golden replays."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from run_exp001_pilot import run_pilot  # noqa: E402


def test_exp001_pilot_pipeline(tmp_path: Path):
    summary = run_pilot(tmp_path / "exp001")
    assert summary["episodes_run"] == 3
    assert summary["rows_persisted"] == 3
    assert summary["by_stop_reason"] == {"stalled": 1, "submitted": 2}
    assert summary["replays_identical_rows"] is True
    assert summary["traces"]["live_exit_code"] == "0"
    assert summary["traces"]["replay1_exit_code"] == "0"
    assert summary["traces"]["replay2_exit_code"] == "0"
    assert "0 divergences" in summary["traces"]["replay2_output_tail"]
    rows = summary["rows"]
    assert rows[0]["stop_reason"] == "stalled"
    assert rows[0]["config_hash"] == summary["config_hash"]
    assert rows[1]["outcome"] == rows[2]["outcome"] == "pass"
    assert rows[1]["prompt_tokens"] == rows[2]["prompt_tokens"] == 22
    assert rows[1]["cached_tokens"] == rows[2]["cached_tokens"] == 10
