"""Tests for CI workflow configuration and test marker discipline."""

from __future__ import annotations

import sys
from pathlib import Path


def test_ci_workflow_exists_and_valid():
    """Verify GitHub Actions CI workflow exists and defines expected jobs and steps."""
    root = Path(__file__).resolve().parent.parent
    ci_file = root / ".github" / "workflows" / "ci.yml"
    assert ci_file.is_file(), f"CI workflow file not found at {ci_file}"

    content = ci_file.read_text(encoding="utf-8")
    # Verify core triggers
    assert "push:" in content
    assert "pull_request:" in content

    # Verify toolchain steps
    assert "ruff check" in content
    assert "mypy" in content
    assert "pytest" in content
    assert "not slow and not docker and not gpu" in content

    # Verify python matrix
    assert "3.11" in content
    assert "3.12" in content


def test_ci_workflow_has_eval_gate():
    """Verify the ISS-040 evaluation gate job, golden test, and micro-suite script."""
    root = Path(__file__).resolve().parent.parent
    content = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "eval-gate:" in content
    assert "test_golden_replay.py" in content
    assert "grade_micro_suite.py" in content
    assert "micro_suite_stats.json" in content


def test_ci_installs_from_lockfile():
    """Verify both CI jobs install pinned deps and check lock drift (ISS-051)."""
    root = Path(__file__).resolve().parent.parent
    content = (root / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert content.count("pip install -r requirements.lock") == 2
    assert content.count("pip install --no-deps -e") == 2
    assert content.count("check_lockfile.py") == 2
    assert 'pip install -e ".[dev]"' not in content


def test_lockfile_satisfies_direct_dependencies():
    sys_path_scripts = str(Path(__file__).resolve().parent.parent / "scripts")
    added = sys_path_scripts not in sys.path
    if added:
        sys.path.insert(0, sys_path_scripts)
    try:
        from check_lockfile import check

        root = Path(__file__).resolve().parent.parent
        assert check(root) == []
    finally:
        if added:
            sys.path.remove(sys_path_scripts)


def test_readme_avoids_unsupported_claims():
    """Guard ISS-052: README must not reintroduce absent capabilities as facts."""
    root = Path(__file__).resolve().parent.parent
    readme = (root / "README.md").read_text(encoding="utf-8")
    absent_phrases = [
        "Prometheus Scraping",
        "Prometheus `/metrics`",
        "read-only mounts",
        "AST diff scanning",
        "Automated escape tests",
        "Real-time cache-hit verification via Prometheus",
        "tree-sitter",
    ]
    for phrase in absent_phrases:
        assert phrase not in readme, f"unsupported claim reintroduced: {phrase}"


def test_simulated_reports_carry_caveat_banners():
    root = Path(__file__).resolve().parent.parent
    tool_modes = (root / "reports" / "tool_call_modes.md").read_text(encoding="utf-8")
    assert "simulated results" in tool_modes.lower()
    assert "not measurements from a real model" in tool_modes
    nondet = (root / "reports" / "nondeterminism.md").read_text(encoding="utf-8")
    assert "mock-based result" in nondet.lower()
    assert "deterministic mock server" in nondet


def test_pyproject_defines_ci_markers():
    """Verify pytest markers are defined in pyproject.toml."""
    root = Path(__file__).resolve().parent.parent
    pyproject = root / "pyproject.toml"
    content = pyproject.read_text(encoding="utf-8")

    assert "slow:" in content
    assert "docker:" in content
    assert "gpu:" in content
