"""Command execution backends for model-driven shell tools (ISS-036).

The ``run`` tool must not execute model-generated shell strings on the host
by default in untrusted episodes.  :class:`HostCommandExecutor` preserves
the original host behaviour for trusted/library use, while
:class:`SandboxCommandExecutor` runs the command inside a
:class:`codeagent.sandbox.DockerSandbox` with the workspace mounted at
``/workspace`` and the configured cgroup/network limits applied.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from codeagent.runner import run_with_timeout
from codeagent.sandbox import DockerSandbox, SandboxConfig, is_docker_available

__all__ = [
    "CommandExecutor",
    "CommandResult",
    "ExecutionError",
    "HostCommandExecutor",
    "SandboxCommandExecutor",
    "make_executor",
]

CONTAINER_WORKDIR = "/workspace"
_TIMEOUT_EXIT_CODES = frozenset({124, 137})


class ExecutionError(RuntimeError):
    """Raised when the requested execution backend cannot be constructed."""


class CommandResult(BaseModel):
    """Normalised result of one shell execution."""

    returncode: int = Field(default=0)
    stdout: bytes = Field(default=b"")
    stderr: bytes = Field(default=b"")
    duration_s: float = Field(default=0.0, ge=0.0)
    truncated: bool = Field(default=False)
    killed: bool = Field(default=False)


@runtime_checkable
class CommandExecutor(Protocol):
    """Backend that runs one shell command and returns a normalised result."""

    def execute(
        self,
        command: str,
        *,
        cwd: Path,
        timeout_s: float,
        max_bytes: int,
    ) -> CommandResult:
        """Run ``command`` with the given working directory and limits."""
        ...

    def close(self) -> None:
        """Release backend resources (no-op for the host executor)."""
        ...


class HostCommandExecutor:
    """Execute commands directly on the host (trusted use only)."""

    def execute(
        self,
        command: str,
        *,
        cwd: Path,
        timeout_s: float,
        max_bytes: int,
    ) -> CommandResult:
        result = run_with_timeout(
            command,
            cwd=str(cwd),
            timeout_s=timeout_s,
            max_bytes=max_bytes,
        )
        return CommandResult(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            duration_s=result.duration_s,
            truncated=result.truncated,
            killed=result.killed,
        )

    def close(self) -> None:
        """Nothing to release."""


def _cap_streams(stdout: bytes, stderr: bytes, max_bytes: int) -> tuple[bytes, bytes, bool]:
    """Cap combined output at ``max_bytes`` (stdout first, then stderr)."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be >= 0")
    if len(stdout) >= max_bytes:
        return stdout[:max_bytes], b"", len(stdout) > max_bytes or bool(stderr)
    remaining = max_bytes - len(stdout)
    if len(stderr) > remaining:
        return stdout, stderr[:remaining], True
    return stdout, stderr, False


class SandboxCommandExecutor:
    """Execute commands inside a Docker sandbox with the repo bind-mounted.

    Parameters
    ----------
    repo_dir:
        Host repository directory mounted read-write at ``/workspace``.
    config:
        Sandbox resource/network configuration. Defaults to
        :class:`SandboxConfig` (network disabled, cgroup limits applied).
    sandbox:
        Optional pre-built sandbox (used by tests); when omitted a real
        :class:`DockerSandbox` is created and started lazily.
    """

    def __init__(
        self,
        repo_dir: str | Path,
        *,
        config: SandboxConfig | None = None,
        sandbox: DockerSandbox | None = None,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve()
        self.config = config or SandboxConfig()
        self._sandbox = sandbox
        self._owns_sandbox = sandbox is None
        self._mounted_dir: Path | None = self.repo_dir if sandbox is None else None

    def _effective_config(self) -> SandboxConfig:
        """Align container uid/gid with the host owner on POSIX (ISS-047).

        The default container user (`nobody`) usually cannot write to a
        host-owned bind mount. On POSIX, run as the host uid:gid so the
        mounted workspace is writable; `no_new_privileges` still applies.
        An explicitly configured user is respected unchanged.
        """
        if os.name == "posix" and self.config.user == "nobody":
            getuid = getattr(os, "getuid", None)
            getgid = getattr(os, "getgid", None)
            if getuid is not None and getgid is not None:
                return self.config.model_copy(update={"user": f"{getuid()}:{getgid()}"})
        return self.config

    def _ensure_sandbox(self, cwd: Path | None = None) -> DockerSandbox:
        """Return a started sandbox with `cwd` (default repo_dir) mounted.

        Owned sandboxes are recreated when the requested workspace differs
        from the current mount, so one executor can grade/verify across
        successive disposable workspaces (ISS-048). An injected sandbox is
        used as-is (tests).
        """
        wanted = (cwd or self.repo_dir).resolve()
        if self._sandbox is not None and (not self._owns_sandbox or self._mounted_dir == wanted):
            return self._sandbox
        if self._sandbox is not None:
            self._sandbox.stop()
        self._sandbox = DockerSandbox(
            self._effective_config(),
            volumes={str(wanted): {"bind": CONTAINER_WORKDIR, "mode": "rw"}},
        )
        self._mounted_dir = wanted
        self._sandbox.start()
        return self._sandbox

    def execute(
        self,
        command: str,
        *,
        cwd: Path,
        timeout_s: float,
        max_bytes: int,
    ) -> CommandResult:
        sandbox = self._ensure_sandbox(cwd)
        seconds = max(1, math.ceil(timeout_s))
        wrapped = ["timeout", "--signal=KILL", str(seconds), "sh", "-lc", command]
        exec_result = sandbox.exec(wrapped, workdir=CONTAINER_WORKDIR)
        stdout, stderr, truncated = _cap_streams(exec_result.stdout, exec_result.stderr, max_bytes)
        return CommandResult(
            returncode=exec_result.exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_s=exec_result.duration_s,
            truncated=truncated,
            killed=exec_result.exit_code in _TIMEOUT_EXIT_CODES,
        )

    def close(self) -> None:
        if self._sandbox is not None:
            self._sandbox.stop()


def make_executor(
    mode: str,
    repo_dir: str | Path,
    *,
    config: SandboxConfig | None = None,
) -> CommandExecutor:
    """Build an executor for ``host``, ``sandbox`` or ``auto``.

    ``auto`` selects the sandbox when Docker is reachable and otherwise
    fails closed with :class:`ExecutionError`; callers must opt in to host
    execution explicitly.
    """
    normalized = mode.strip().lower()
    if normalized == "host":
        return HostCommandExecutor()
    if normalized == "sandbox":
        return SandboxCommandExecutor(repo_dir, config=config)
    if normalized == "auto":
        if is_docker_available():
            return SandboxCommandExecutor(repo_dir, config=config)
        raise ExecutionError(
            "Docker is not available; refusing to execute model commands on the host. "
            "Pass --execution host to opt in explicitly."
        )
    raise ExecutionError(f"Unsupported execution mode: '{mode}' (expected auto, sandbox, host)")
