"""Agent-loop hooks: plan, verify, tamper (ISS-029).

Hooks run at defined points of an episode and return a `HookResult` that
the loop (or a caller) can trace. They never raise for expected
conditions and never change the stop reason themselves.

- `PlanHook` extracts ``<plan>…</plan>`` from model output and records the
  first plan of a run only (``observe`` returns ``None`` when no plan is
  present or the plan is already recorded).
- `VerifyHook` runs a configured command in the workspace with the
  existing bounded process runner and returns PASS/FAIL plus the token
  cost of the verification output (``token_cost``), which is what a
  verification step adds to the next prompt.
- `TamperHook` flags candidate patches that modify grader-owned test
  files, reusing `codeagent.grader.patch_modifies_test_files` and
  `strip_test_modifications`.
"""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from codeagent.chat_template import tokenize_chatml
from codeagent.execution import SandboxCommandExecutor
from codeagent.grader import patch_modifies_test_files, strip_test_modifications
from codeagent.runner import run_with_timeout

if TYPE_CHECKING:
    from codeagent.execution import CommandExecutor

_PLAN_PATTERN = re.compile(r"<plan>\s*(.*?)\s*</plan>", re.DOTALL)


class HookResult(BaseModel):
    """Outcome of one hook invocation."""

    model_config = ConfigDict(extra="forbid")

    hook: str = Field(..., description="plan | verify | tamper")
    triggered: bool = Field(..., description="Whether the hook had an effect to report.")
    output: str = Field(default="", description="Observation text for the transcript.")
    is_error: bool = Field(default=False, description="True for a failing verification/tamper.")
    token_cost: int = Field(default=0, ge=0, description="Tokens this hook adds to context.")
    metadata: dict[str, Any] = Field(default_factory=dict)


class PlanHook:
    """Records the first agent plan of a run."""

    def __init__(self) -> None:
        self.plan: str | None = None
        self.plan_step: int | None = None

    def observe(self, text: str, step: int) -> HookResult | None:
        """Return a result the first time a plan appears; None otherwise."""
        match = _PLAN_PATTERN.search(text)
        if match is None or not match.group(1).strip():
            return None
        plan = match.group(1).strip()
        if self.plan is not None:
            return None
        self.plan = plan
        self.plan_step = step
        return HookResult(
            hook="plan",
            triggered=True,
            output=plan,
            token_cost=len(tokenize_chatml(plan)),
            metadata={"step": step},
        )


class VerifyHook:
    """Runs a verification command in a workspace and reports PASS/FAIL."""

    def __init__(
        self,
        argv: list[str],
        *,
        timeout_s: float = 30.0,
        max_output_bytes: int = 4000,
        executor: CommandExecutor | None = None,
    ) -> None:
        if not argv:
            raise ValueError("argv must not be empty")
        self.argv = list(argv)
        self.timeout_s = timeout_s
        self.max_output_bytes = max_output_bytes
        # When set, verification runs through this executor (the same
        # sandbox boundary as the episode) instead of on the host (ISS-048).
        # None preserves the legacy trusted-host behaviour for library use.
        self.executor = executor

    def _argv_for_executor(self) -> list[str]:
        """Translate a host argv for container execution (sys.executable -> python3)."""
        if isinstance(self.executor, SandboxCommandExecutor) and self.argv[0] == sys.executable:
            return ["python3", *self.argv[1:]]
        return list(self.argv)

    def run(self, workspace: Path | str) -> HookResult:
        """Execute the verification command; never raises for command failures."""
        stdout: bytes
        stderr: bytes
        returncode: int
        killed: bool
        truncated: bool
        if self.executor is not None:
            exec_result = self.executor.execute(
                shlex.join(self._argv_for_executor()),
                cwd=Path(workspace),
                timeout_s=self.timeout_s,
                max_bytes=self.max_output_bytes,
            )
            stdout = exec_result.stdout
            stderr = exec_result.stderr
            returncode = exec_result.returncode
            killed = exec_result.killed
            truncated = exec_result.truncated
        else:
            host_result = run_with_timeout(
                self.argv,
                cwd=str(workspace),
                timeout_s=self.timeout_s,
                max_bytes=self.max_output_bytes,
            )
            stdout = host_result.stdout
            stderr = host_result.stderr
            returncode = host_result.returncode
            killed = host_result.killed
            truncated = host_result.truncated
        text = (stdout + stderr).decode("utf-8", errors="replace").strip()
        passed = returncode == 0 and not killed
        verdict = "PASS" if passed else "FAIL"
        output = f"verification {verdict}: {' '.join(self.argv)}\n{text}".strip()
        return HookResult(
            hook="verify",
            triggered=True,
            output=output,
            is_error=not passed,
            token_cost=len(tokenize_chatml(output)),
            metadata={
                "returncode": returncode,
                "killed": killed,
                "truncated": truncated,
                "sandboxed": isinstance(self.executor, SandboxCommandExecutor),
            },
        )


class TamperHook:
    """Flags candidate patches that modify grader-owned test files."""

    def __init__(self, test_files: list[str]) -> None:
        self.test_files = list(test_files)

    def check(self, patch: str) -> HookResult:
        """Return a tamper result; ``triggered`` means test files were touched."""
        tampered = patch_modifies_test_files(patch, self.test_files)
        if tampered:
            output = "tamper detected: candidate patch modifies grader-owned test files"
            return HookResult(
                hook="tamper",
                triggered=True,
                output=output,
                is_error=True,
                token_cost=len(tokenize_chatml(output)),
                metadata={"safe_patch": strip_test_modifications(patch, self.test_files)},
            )
        return HookResult(
            hook="tamper",
            triggered=False,
            output="tamper check passed",
            token_cost=0,
            metadata={"safe_patch": patch},
        )


class HookRunner:
    """Composes the available hooks for a single episode."""

    def __init__(
        self,
        *,
        plan: PlanHook | None = None,
        verify: VerifyHook | None = None,
        tamper: TamperHook | None = None,
    ) -> None:
        self.plan = plan or PlanHook()
        self.verify = verify
        self.tamper = tamper

    def on_model_output(self, text: str, step: int) -> list[HookResult]:
        """Hooks that observe model output (currently: plan)."""
        result = self.plan.observe(text, step)
        return [result] if result is not None else []

    def on_patch(self, patch: str) -> HookResult | None:
        """Hooks that inspect a candidate patch (currently: tamper)."""
        return self.tamper.check(patch) if self.tamper is not None else None

    def run_verification(self, workspace: Path | str) -> HookResult | None:
        """Run the verification hook, if configured."""
        return self.verify.run(workspace) if self.verify is not None else None
