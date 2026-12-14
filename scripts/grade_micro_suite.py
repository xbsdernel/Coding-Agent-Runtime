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

The grade table is also summarised statistically (ISS-035): each repo is
a task cluster and each patch type gets support, ``pass@k``, ``pass^k``
and a seeded 95% cluster-bootstrap CI from :mod:`codeagent.stats`. The
summary is written as deterministic JSON (``--stats-output``) and printed.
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

from codeagent.execution import (  # noqa: E402
    ExecutionError,
    HostCommandExecutor,
    SandboxCommandExecutor,
    make_executor,
)
from codeagent.grader import patch_modifies_test_files  # noqa: E402
from codeagent.sandbox import SandboxConfig  # noqa: E402
from codeagent.stats import cluster_bootstrap_ci, pass_at_k, pass_pow_k  # noqa: E402

PATCH_TYPES = ("gold", "trap")


def _run(cmd: list[str], cwd: Path, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, check=False, **kwargs)


def grade_one(suite_dir: Path, entry: dict, patch_type: str, executor=None) -> str:
    """Grade one patch of one micro-repo in isolation. Returns PASS/FAIL.

    With a non-host `executor`, tests run through that executor's sandbox
    boundary (ISS-048) in the disposable workspace copy; `None`/host keeps
    the legacy trusted-host path used by library callers and unit tests.
    """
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
        if executor is not None and not isinstance(executor, HostCommandExecutor):
            python = "python3" if isinstance(executor, SandboxCommandExecutor) else sys.executable
            command = f"PYTHONPATH=/workspace {python} -m pytest -q -p no:cacheprovider"
            result = executor.execute(command, cwd=work, timeout_s=120, max_bytes=1_000_000)
            return (
                "PASS"
                if (result.returncode == 0 and not result.killed and not tampered)
                else "FAIL"
            )
        env = os.environ.copy()
        env["PYTHONPATH"] = str(work)
        proc = _run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"],
            work,
            env=env,
            timeout=120,
        )
        return "PASS" if (proc.returncode == 0 and not tampered) else "FAIL"


def grade_micro_suite(suite_dir: Path, output_csv: Path, executor=None) -> list[dict[str, str]]:
    """Grade every micro-repo/patch pair and write the summary CSV.

    Returns the rows (in CSV order). Idempotent: deterministic ordering,
    no timestamps, atomic replace of the output file.
    """
    manifest = json.loads((suite_dir / "manifest.json").read_text(encoding="utf-8"))
    rows: list[dict[str, str]] = []
    for entry in manifest["tasks"]:
        for patch_type in PATCH_TYPES:
            verdict = grade_one(suite_dir, entry, patch_type, executor=executor)
            rows.append({"repo": entry["id"], "patch_type": patch_type, "verdict": verdict})
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    tmp_csv = output_csv.with_suffix(".csv.tmp")
    with tmp_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["repo", "patch_type", "verdict"])
        writer.writeheader()
        writer.writerows(rows)
    tmp_csv.replace(output_csv)
    return rows


def _verdict_passed(verdict: str) -> bool:
    """Map a grade-table verdict to a boolean (anything but PASS is a fail)."""
    return verdict.strip().upper() == "PASS"


def _round6(value: float | None) -> float | None:
    """Round for stable JSON, preserving ``None`` for absent metrics."""
    return None if value is None else round(value, 6)


def summarise(
    rows: list[dict[str, str]],
    *,
    k: int = 1,
    n_boot: int = 2000,
    alpha: float = 0.05,
    seed: int = 0,
) -> dict[str, object]:
    """Summarise a grade table per patch type, treating repos as clusters.

    ``rows`` is the ``repo,patch_type,verdict`` table produced by
    :func:`grade_micro_suite`. Each repo is one task cluster; repeated rows
    for the same repo/patch type (e.g. several episodes) become multiple
    samples in that cluster, so ``pass@k``/``pass^k`` are well defined.

    Returns a deterministic, JSON-serialisable mapping. Missing patch types
    (partial tables) and empty tables are represented explicitly with
    ``support=0`` and ``None`` metrics — no NaN, no undefined JSON values.
    """
    if k < 1:
        raise ValueError("k must be >= 1")
    clusters: dict[str, dict[str, list[bool]]] = {}
    for row in rows:
        patch_type = row["patch_type"]
        repo = row["repo"]
        clusters.setdefault(patch_type, {}).setdefault(repo, []).append(
            _verdict_passed(row["verdict"])
        )

    extra_types = [pt for pt in clusters if pt not in PATCH_TYPES]
    entries: list[dict[str, object]] = []
    for patch_type in (*PATCH_TYPES, *extra_types):
        repo_outcomes = clusters.get(patch_type, {})
        support = len(repo_outcomes)
        samples = sum(len(outcomes) for outcomes in repo_outcomes.values())
        entry: dict[str, object] = {
            "patch_type": patch_type,
            "support": support,
            "samples": samples,
            f"pass@{k}": None,
            f"pass^{k}": None,
            "ci_low": None,
            "ci_high": None,
        }
        if support:
            series = list(repo_outcomes.values())
            if any(len(outcomes) < k for outcomes in series):
                raise ValueError(
                    f"patch type '{patch_type}' has a cluster with fewer than k={k} samples"
                )
            low, high = cluster_bootstrap_ci(
                series,
                lambda sample: pass_at_k(sample, k),
                n_boot=n_boot,
                alpha=alpha,
                seed=seed,
            )
            entry[f"pass@{k}"] = _round6(pass_at_k(series, k))
            entry[f"pass^{k}"] = _round6(pass_pow_k(series, k))
            entry["ci_low"] = _round6(low)
            entry["ci_high"] = _round6(high)
        entries.append(entry)

    return {
        "k": k,
        "alpha": alpha,
        "n_boot": n_boot,
        "seed": seed,
        "patch_types": entries,
    }


def write_stats_json(summary: dict[str, object], output_json: Path) -> str:
    """Write ``summary`` as deterministic JSON and return the serialised text.

    Keys are sorted and the payload contains no timestamps, so identical
    grade tables produce byte-identical files.
    """
    text = json.dumps(summary, indent=2, sort_keys=True) + "\n"
    output_json.parent.mkdir(parents=True, exist_ok=True)
    tmp_json = output_json.with_suffix(output_json.suffix + ".tmp")
    with tmp_json.open("w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    tmp_json.replace(output_json)
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description="Grade micro-suite gold/trap patches")
    parser.add_argument("--suite-dir", default="micro_suite", help="Micro-suite root")
    parser.add_argument(
        "--output",
        default="reports/micro_suite_results.csv",
        help="Path to output summary CSV",
    )
    parser.add_argument(
        "--stats-output",
        default="reports/micro_suite_stats.json",
        help="Path to output statistical summary JSON",
    )
    parser.add_argument("--stats-seed", type=int, default=0, help="Bootstrap RNG seed")
    parser.add_argument("--stats-n-boot", type=int, default=2000, help="Bootstrap resamples")
    parser.add_argument("--stats-alpha", type=float, default=0.05, help="CI tail probability")
    parser.add_argument(
        "--execution",
        choices=["auto", "sandbox", "host"],
        default="auto",
        help="Test execution backend. 'auto' uses the Docker sandbox when "
        "available and fails closed otherwise; 'host' is an explicit opt-in "
        "for trusted patches only.",
    )
    parser.add_argument(
        "--sandbox-image",
        default="python:3.12-slim",
        help="Container image for sandboxed grading (must contain python3 + pytest)",
    )
    args = parser.parse_args()
    suite_dir = Path(args.suite_dir)
    try:
        executor = make_executor(
            args.execution,
            suite_dir,
            config=SandboxConfig(image=args.sandbox_image),
        )
    except ExecutionError as exc:
        print(f"ERROR: {exc}")
        raise SystemExit(1) from exc
    try:
        rows = grade_micro_suite(suite_dir, Path(args.output), executor=executor)
    finally:
        executor.close()
    summary = summarise(
        rows,
        n_boot=args.stats_n_boot,
        alpha=args.stats_alpha,
        seed=args.stats_seed,
    )
    stats_text = write_stats_json(summary, Path(args.stats_output))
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
    print(f"Statistical summary written to {args.stats_output}:")
    print(stats_text, end="")
    print("=" * 70)
    if not all_ok:
        print("VALIDATION FAILED: at least one verdict did not match expectations.")
        raise SystemExit(1)
    print("ALL VERDICTS MATCH EXPECTATIONS.")


if __name__ == "__main__":
    main()
