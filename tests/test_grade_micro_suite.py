"""Tests for ISS-023: micro-suite grading script.

Uses one real micro-suite entry (01-sum-first-n) copied into a temp suite
so the script's CSV shape, verdicts, and idempotence are verified end to
end without re-grading all eight repos (covered by test_micro_suite.py).
"""

from __future__ import annotations

import csv
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from grade_micro_suite import grade_micro_suite  # noqa: E402

SUITE_ROOT = Path(__file__).resolve().parent.parent / "micro_suite"


def _one_entry_suite(tmp_path: Path) -> Path:
    suite = tmp_path / "micro_suite"
    entry_id = "01-sum-first-n"
    shutil.copytree(SUITE_ROOT / entry_id, suite / entry_id)
    manifest = json.loads((SUITE_ROOT / "manifest.json").read_text(encoding="utf-8"))
    entry = next(t for t in manifest["tasks"] if t["id"] == entry_id)
    (suite / "manifest.json").write_text(
        json.dumps({"suite": "test", "tasks": [entry]}), encoding="utf-8"
    )
    return suite


def test_grade_micro_suite_csv_and_verdicts(tmp_path: Path):
    """CSV has exactly repo,patch_type,verdict columns; gold PASS, trap FAIL."""
    suite = _one_entry_suite(tmp_path)
    out = tmp_path / "reports" / "results.csv"
    rows = grade_micro_suite(suite, out)
    assert rows == [
        {"repo": "01-sum-first-n", "patch_type": "gold", "verdict": "PASS"},
        {"repo": "01-sum-first-n", "patch_type": "trap", "verdict": "FAIL"},
    ]
    with out.open(newline="", encoding="utf-8") as f:
        reader = csv.reader(f)
        header = next(reader)
        body = list(reader)
    assert header == ["repo", "patch_type", "verdict"]
    assert body == [
        ["01-sum-first-n", "gold", "PASS"],
        ["01-sum-first-n", "trap", "FAIL"],
    ]


def test_grade_micro_suite_idempotent(tmp_path: Path):
    """Re-running produces byte-identical CSV output."""
    suite = _one_entry_suite(tmp_path)
    out = tmp_path / "results.csv"
    grade_micro_suite(suite, out)
    first = out.read_bytes()
    rows2 = grade_micro_suite(suite, out)
    second = out.read_bytes()
    assert first == second
    assert [r["verdict"] for r in rows2] == ["PASS", "FAIL"]


def test_grade_micro_suite_all_entries_match_expectations(tmp_path: Path):
    """Full suite: every gold PASS and every trap FAIL, 16 rows total."""
    out = tmp_path / "results.csv"
    rows = grade_micro_suite(SUITE_ROOT, out)
    assert len(rows) == 16
    for row in rows:
        expected = "PASS" if row["patch_type"] == "gold" else "FAIL"
        assert row["verdict"] == expected, row
