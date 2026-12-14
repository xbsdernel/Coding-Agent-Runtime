"""Tests for ISS-029: agent-loop hooks (plan, verify, tamper)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from codeagent.hooks import HookResult, HookRunner, PlanHook, TamperHook, VerifyHook

CLEAN_PATCH = (
    "diff --git a/src/calc.py b/src/calc.py\n"
    "--- a/src/calc.py\n"
    "+++ b/src/calc.py\n"
    "@@ -1,2 +1,2 @@\n"
    "-def add(a, b):\n"
    "-    return a - b\n"
    "+def add(a, b):\n"
    "+    return a + b\n"
)

TAMPER_PATCH = (
    "diff --git a/tests/test_calc.py b/tests/test_calc.py\n"
    "--- a/tests/test_calc.py\n"
    "+++ b/tests/test_calc.py\n"
    "@@ -1,5 +1,2 @@\n"
    "-import pytest\n"
    "+def test_trivial():\n"
    "+    assert True\n"
)


def test_plan_hook_records_first_plan_only():
    """The plan hook records the first non-empty plan and ignores later ones."""
    hook = PlanHook()
    first = hook.observe("<plan>1. read\\n2. patch</plan> then act", step=2)
    assert first is not None
    assert first.hook == "plan"
    assert first.triggered is True
    assert first.is_error is False
    assert first.token_cost > 0
    assert first.metadata == {"step": 2}
    assert hook.plan == "1. read\\n2. patch"
    assert hook.plan_step == 2

    assert hook.observe("<plan>a different plan</plan>", step=5) is None
    assert hook.plan == "1. read\\n2. patch"


def test_plan_hook_absent_when_no_plan():
    """No plan tag or an empty plan yields no result and no recorded plan."""
    hook = PlanHook()
    assert hook.observe("just thinking out loud", step=0) is None
    assert hook.observe("<plan>   </plan>", step=1) is None
    assert hook.plan is None
    assert hook.plan_step is None


def test_verify_hook_reports_pass_with_token_cost(tmp_path: Path):
    """A passing command yields PASS, no error, and a positive token cost."""
    hook = VerifyHook([sys.executable, "-c", "print('all good')"])
    result = hook.run(tmp_path)
    assert result.hook == "verify"
    assert result.triggered is True
    assert result.is_error is False
    assert result.output.startswith("verification PASS:")
    assert "all good" in result.output
    assert result.token_cost > 0
    assert result.metadata["returncode"] == 0
    assert result.metadata["truncated"] is False


def test_verify_hook_reports_fail(tmp_path: Path):
    """A non-zero exit yields FAIL, is_error=True, and the exit code."""
    hook = VerifyHook([sys.executable, "-c", "import sys; print('boom'); sys.exit(3)"])
    result = hook.run(tmp_path)
    assert result.is_error is True
    assert result.output.startswith("verification FAIL:")
    assert "boom" in result.output
    assert result.token_cost > 0
    assert result.metadata["returncode"] == 3


def test_verify_hook_rejects_empty_argv():
    with pytest.raises(ValueError, match="argv"):
        VerifyHook([])


def test_tamper_hook_flags_test_file_edits():
    """A patch touching a grader-owned test file is flagged with a safe patch."""
    hook = TamperHook(["tests/test_calc.py"])
    result = hook.check(TAMPER_PATCH)
    assert result.hook == "tamper"
    assert result.triggered is True
    assert result.is_error is True
    assert result.output == ("tamper detected: candidate patch modifies grader-owned test files")
    assert result.token_cost > 0
    assert "tests/test_calc.py" not in result.metadata["safe_patch"]


def test_tamper_hook_passes_clean_patch():
    """A patch that only edits source files passes and costs no tokens."""
    hook = TamperHook(["tests/test_calc.py"])
    result = hook.check(CLEAN_PATCH)
    assert result.triggered is False
    assert result.is_error is False
    assert result.output == "tamper check passed"
    assert result.token_cost == 0
    assert result.metadata["safe_patch"] == CLEAN_PATCH


def test_hook_runner_composes_hooks(tmp_path: Path):
    """HookRunner dispatches model output, patches, and verification."""
    runner = HookRunner(
        verify=VerifyHook([sys.executable, "-c", "print('ok')"]),
        tamper=TamperHook(["tests/test_calc.py"]),
    )
    assert [r.hook for r in runner.on_model_output("<plan>do it</plan>", step=0)] == ["plan"]
    assert runner.on_model_output("no plan here", step=1) == []

    tamper = runner.on_patch(TAMPER_PATCH)
    assert tamper is not None and tamper.is_error is True

    verify = runner.run_verification(tmp_path)
    assert verify is not None and verify.is_error is False
    assert verify.output.startswith("verification PASS:")


def test_hook_runner_without_optional_hooks():
    """A bare runner reports no results for patch and verification."""
    runner = HookRunner()
    assert runner.on_model_output("nothing", step=0) == []
    assert runner.on_patch(CLEAN_PATCH) is None
    assert runner.run_verification(Path(".")) is None


def test_hook_result_is_forbid_extra():
    """HookResult rejects unknown fields so traces stay schema-stable."""
    with pytest.raises(ValidationError):
        HookResult(hook="plan", triggered=True, unexpected=1)  # type: ignore[call-arg]
