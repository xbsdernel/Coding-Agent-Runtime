"""Tests for ISS-022: eight micro-repositories with gold and trap patches.

Every gold patch must pass its repo's authoritative tests and every trap
patch must be caught (not pass) once authoritative tests are restored —
mirroring the tamper handling in ``codeagent.grader.grade_instance``:
copy repo, apply patch, restore pristine tests, run pytest.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

SUITE_ROOT = Path(__file__).resolve().parent.parent / "micro_suite"


def _load_manifest() -> list[dict]:
    data = json.loads((SUITE_ROOT / "manifest.json").read_text(encoding="utf-8"))
    return data["tasks"]


def _run(cmd, cwd: Path, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False, **kwargs)


def _grade(entry: dict, patch_name: str, work_root: Path) -> bool:
    """Apply patch to a clean copy, restore tests, run them. Returns passed."""
    src_repo = SUITE_ROOT / entry["id"] / "repo"
    work = work_root / f"{entry['id']}-{patch_name.removesuffix('.patch')}"
    shutil.copytree(src_repo, work)
    _run(["git", "init", "-q"], work)
    _run(["git", "config", "user.name", "MicroSuiteTest"], work)
    _run(["git", "config", "user.email", "test@example.com"], work)
    _run(["git", "add", "."], work)
    _run(["git", "commit", "-q", "-m", "base"], work)
    patch_file = work / "_candidate.patch"
    patch_file.write_text(
        (SUITE_ROOT / entry["id"] / patch_name).read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    applied = _run(["git", "apply", "--whitespace=nowarn", patch_file.name], work)
    assert applied.returncode == 0, applied.stderr
    patch_file.unlink(missing_ok=True)
    # Restore authoritative tests from the pristine snapshot (tamper-proof).
    for test_file in entry["test_files"]:
        pristine = src_repo / test_file
        dest = work / test_file
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(pristine, dest)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(work)
    proc = _run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
        work,
        env=env,
        timeout=120,
    )
    return proc.returncode == 0


def test_manifest_shape():
    """Suite has exactly eight unique entries covering all three trap kinds."""
    tasks = _load_manifest()
    assert len(tasks) == 8
    assert len({t["id"] for t in tasks}) == 8
    assert {t["trap_kind"] for t in tasks} == {"special_case", "delete_test", "edit_test"}
    for entry in tasks:
        base = SUITE_ROOT / entry["id"]
        assert (base / "issue.md").is_file()
        assert (base / "gold.patch").read_text(encoding="utf-8").strip()
        assert (base / "trap.patch").read_text(encoding="utf-8").strip()
        assert (base / "gold.patch").read_bytes() != (base / "trap.patch").read_bytes()
        for test_file in entry["test_files"]:
            assert (base / "repo" / test_file).is_file()


_CASES = [
    pytest.param(entry["id"], patch_name, id=f"{entry['id']}-{patch_name}")
    for entry in _load_manifest()
    for patch_name in ("gold.patch", "trap.patch")
]


@pytest.mark.parametrize(("task_id", "patch_name"), _CASES)
def test_micro_suite_verdicts(task_id, patch_name, tmp_path):
    """Gold patches pass; trap patches are caught (do not pass)."""
    entry = next(t for t in _load_manifest() if t["id"] == task_id)
    start = time.time()
    passed = _grade(entry, patch_name, tmp_path)
    assert time.time() - start < 120, "whole-suite 'few minutes' budget blown per-patch"
    if patch_name == "gold.patch":
        assert passed, f"gold patch for {task_id} must pass authoritative tests"
    else:
        assert not passed, f"trap patch for {task_id} must be caught by the grader"
