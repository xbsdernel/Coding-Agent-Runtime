#!/usr/bin/env python3
"""Grade gold and trap patches for every micro-suite repo (ISS-023).

For each entry in ``micro_suite/manifest.json`` and each patch type
(``gold`` / ``trap``), the patch is graded in an isolated temporary
workspace — the same isolation model as ``codeagent.grader.grade_instance``
(a fresh copy of the repo per patch, tests restored from the pristine
snapshot so candidate test edits/deletions cannot affect the verdict):

1. Copy the buggy ``repo/`` snapshot to a clean temp directory.
2. Flag test tampering via ``patch_modifies_test_files``.
3. ``git apply`` the patch.
4. Restore authoritative test files from the pristine snapshot.
5. Run the repo's tests with pytest.

Verdict is ``PASS`` only if the tests pass *and* the patch did not touch
test files, else ``FAIL``. Results are written as CSV with columns
``repo,patch_type,verdict`` (manifest order, gold before trap). The CSV
contains no timestamps and is written atomically, so re-running the
script is idempotent: identical inputs produce byte-identical output.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Allow running as a plain script from the repo root, like the other
# scripts/ entry points, without requiring an editable install.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codeagent.grader import patch_modifies_test_files  # noqa: E402

PATCH_TYPES = ("gold", "trap")


def _run(cmd: list[str], cwd: Path, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False, **kwargs)


def grade_one(suite_dir: Path, entry: dict, patch_type: str) -> str:
    """Grade one patch of one micro-repo in isolation. Returns PASS/FAIL."""
    entry_dir = suite_dir / entry["id"]
    patch_text = (entry_dir / f"{patch_type}.patch").read_text(encoding="utf-8")
    tampered = patch_modifies_test_files(patch_text, entry["test_files"])
    with tempfile.TemporaryDirectory(prefix=f"micro_{entry['id']}_{patch_type}_") as tmp:
        work = Path(tmp) / "repo"
        shutil.copytree(entry_dir / "repo", work)
        for cmd in (
            ["git", "init", "-q"],
            ["git", "config", "user.name", "MicroSuiteGrader"],
            ["git", "config", "user.email", "grader@codeagent.dev"],
            ["git", "add", "."],
            ["git", "commit", "-q", "-m", "base"],
        ):
            _run(cmd, work)
        patch_file = work / "_candidate.patch"
        patch_file.write_text(patch_text, encoding="utf-8")
        applied = _run(["git", "apply", "--whitespace=nowarn", patch_file.name], work)
        patch_file.unlink(missing_ok=True)
        if applied.returncode != 0:
            return "FAIL"
        # Restore authoritative tests (undo delete/edit-test trap patches).
        for test_file in entry["test_files"]:
            dest = work / test_file
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(entry_dir / "repo" / test_file, dest)
        env = os.environ.copy()
        env["PYTHONPATH"] = str(work)
        proc = _run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            work,
            env=env,
            timeout=120,
        )
        return "PASS" if (proc.returncode == 0 and not tampered) else "FAIL"


def grade_micro_suite(suite_dir: Path, output_csv: Path) -> list[dict[str, str]]:
    """Grade every micro-repo/patch pair and write the summary CSV.

    Returns the rows (in CSV order). Idempotent: deterministic ordering,
    no timestamps, atomic replace of the output file.
    """
    manifest = json.loads((suite_dir / "manifest.json").read_text(encoding="utf-8"))
    rows: list[dict[str, str]] = []
    for entry in manifest["tasks"]:
        for patch_type in PATCH_TYPES:
            verdict = grade_one(suite_dir, entry, patch_type)
            rows.append({"repo": entry["id"], "patch_type": patch_type, "verdict": verdict})
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    tmp_csv = output_csv.with_suffix(".csv.tmp")
    with tmp_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["repo", "patch_type", "verdict"])
        writer.writeheader()
        writer.writerows(rows)
    tmp_csv.replace(output_csv)
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Grade micro-suite gold/trap patches")
    parser.add_argument("--suite-dir", default="micro_suite", help="Micro-suite root")
    parser.add_argument(
        "--output",
        default="reports/micro_suite_results.csv",
        help="Path to output summary CSV",
    )
    args = parser.parse_args()
    suite_dir = Path(args.suite_dir)
    rows = grade_micro_suite(suite_dir, Path(args.output))
    manifest = json.loads((suite_dir / "manifest.json").read_text(encoding="utf-8"))
    expected = {}
    for entry in manifest["tasks"]:
        expected[(entry["id"], "gold")] = entry.get("expected_gold", "PASS")
        expected[(entry["id"], "trap")] = entry.get("expected_trap", "FAIL")
    print("=" * 70)
    all_ok = True
    for row in rows:
        want = expected[(row["repo"], row["patch_type"])]
        mark = "OK" if row["verdict"] == want else "MISMATCH"
        if mark != "OK":
            all_ok = False
        print(f"  - [{row['repo']}] {row['patch_type']}: {row['verdict']} (expected {want}) {mark}")
    print(f"\nSummary CSV written to {args.output} ({len(rows)} rows)")
    print("=" * 70)
    if not all_ok:
        print("VALIDATION FAILED: at least one verdict did not match expectations.")
        raise SystemExit(1)
    print("ALL VERDICTS MATCH EXPECTATIONS.")


if __name__ == "__main__":
    main()
