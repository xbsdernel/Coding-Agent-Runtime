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

from grade_micro_suite import (  # noqa: E402
    grade_micro_suite,
    summarise,
    write_stats_json,
)
from grade_micro_suite import (
    main as grade_main,
)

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


def _rows(patch_type: str, verdicts: list[str], repo_prefix: str = "r") -> list[dict[str, str]]:
    return [
        {"repo": f"{repo_prefix}{i}", "patch_type": patch_type, "verdict": verdict}
        for i, verdict in enumerate(verdicts)
    ]


def test_summarise_hand_computed_rates_and_ci_contains_point():
    """Per-patch-type rates match hand-computed values; CI brackets the point."""
    rows = _rows("gold", ["PASS", "PASS", "FAIL", "PASS"]) + _rows(
        "trap", ["PASS", "PASS", "PASS", "PASS"]
    )
    summary = summarise(rows)
    assert summary["k"] == 1
    assert summary["seed"] == 0
    gold, trap = summary["patch_types"]
    assert gold == {
        "patch_type": "gold",
        "support": 4,
        "samples": 4,
        "pass@1": 0.75,
        "pass^1": 0.75,
        "ci_low": gold["ci_low"],
        "ci_high": gold["ci_high"],
    }
    assert gold["ci_low"] <= 0.75 <= gold["ci_high"]
    assert 0.0 <= gold["ci_low"] <= gold["ci_high"] <= 1.0
    assert trap["support"] == 4
    assert trap["pass@1"] == 1.0
    assert trap["pass^1"] == 1.0
    assert (trap["ci_low"], trap["ci_high"]) == (1.0, 1.0)


def test_summarise_treats_repeated_rows_as_cluster_samples():
    """Several episodes for one repo stay inside that repo's cluster."""
    rows = [
        {"repo": "only-repo", "patch_type": "gold", "verdict": verdict}
        for verdict in ("PASS", "FAIL", "PASS")
    ]
    summary = summarise(rows)
    gold = summary["patch_types"][0]
    assert gold["support"] == 1
    assert gold["samples"] == 3
    assert gold["pass@1"] == round(2 / 3, 6)
    assert gold["pass^1"] == round(2 / 3, 6)


def test_summarise_empty_table_is_explicit_not_nan():
    """An empty grade table yields zero support and null metrics, valid JSON."""
    summary = summarise([])
    assert [entry["patch_type"] for entry in summary["patch_types"]] == ["gold", "trap"]
    for entry in summary["patch_types"]:
        assert entry["support"] == 0
        assert entry["samples"] == 0
        assert entry["pass@1"] is None
        assert entry["pass^1"] is None
        assert entry["ci_low"] is None
        assert entry["ci_high"] is None
    text = json.dumps(summary, sort_keys=True)
    assert "NaN" not in text and "Infinity" not in text


def test_summarise_partial_table_reports_missing_patch_type():
    """A gold-only table reports trap with zero support instead of crashing."""
    summary = summarise(_rows("gold", ["PASS", "FAIL"]))
    gold, trap = summary["patch_types"]
    assert gold["support"] == 2 and gold["pass@1"] == 0.5
    assert trap["support"] == 0 and trap["pass@1"] is None


def test_summarise_rejects_unknown_extra_patch_type_gracefully():
    """Extra patch types are summarised after the canonical gold/trap entries."""
    summary = summarise(_rows("silver", ["PASS"]))
    assert [entry["patch_type"] for entry in summary["patch_types"]] == [
        "gold",
        "trap",
        "silver",
    ]
    assert summary["patch_types"][2]["pass@1"] == 1.0


def test_write_stats_json_is_byte_identical_across_runs(tmp_path: Path):
    """Re-writing the same summary produces byte-identical JSON."""
    summary = summarise(
        _rows("gold", ["PASS", "FAIL", "PASS"]) + _rows("trap", ["FAIL", "FAIL", "PASS"])
    )
    first_path = tmp_path / "stats.json"
    second_path = tmp_path / "stats2.json"
    text = write_stats_json(summary, first_path)
    write_stats_json(summary, second_path)
    assert first_path.read_bytes() == second_path.read_bytes()
    assert text.encode("utf-8") == first_path.read_bytes()
    assert first_path.read_text(encoding="utf-8").endswith("\n")


def test_one_entry_suite_stats_end_to_end(tmp_path: Path, capsys):
    """Grading a one-entry suite then summarising matches hand-computed values."""
    suite = _one_entry_suite(tmp_path)
    out = tmp_path / "reports" / "results.csv"
    stats_out = tmp_path / "reports" / "stats.json"
    rows = grade_micro_suite(suite, out)
    summary = summarise(rows)
    text = write_stats_json(summary, stats_out)

    gold, trap = summary["patch_types"]
    assert gold["support"] == 1 and gold["pass@1"] == 1.0
    assert trap["support"] == 1 and trap["pass@1"] == 0.0
    assert gold["ci_low"] <= gold["pass@1"] <= gold["ci_high"]
    assert trap["ci_low"] <= trap["pass@1"] <= trap["ci_high"]
    assert json.loads(stats_out.read_text(encoding="utf-8")) == summary
    assert text.encode("utf-8") == stats_out.read_bytes()

    # The CLI path writes the same artefacts and prints the summary.
    cli_stats = tmp_path / "cli" / "stats.json"
    grade_main_argv = [
        "grade_micro_suite.py",
        "--suite-dir",
        str(suite),
        "--output",
        str(tmp_path / "cli" / "results.csv"),
        "--stats-output",
        str(cli_stats),
    ]
    old_argv = sys.argv
    try:
        sys.argv = grade_main_argv
        grade_main()
    finally:
        sys.argv = old_argv
    captured = capsys.readouterr()
    assert "Statistical summary written to" in captured.out
    assert '"pass@1": 1.0' in captured.out
    assert cli_stats.read_bytes() == stats_out.read_bytes()
