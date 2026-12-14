"""Tests for ISS-036: command execution backends."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from codeagent.execution import (
    CommandResult,
    ExecutionError,
    HostCommandExecutor,
    SandboxCommandExecutor,
    make_executor,
)
from codeagent.sandbox import ContainerExecResult, DockerSandbox
from codeagent.tools import CoreToolRegistry


class FakeSandbox:
    def __init__(self, result: ContainerExecResult) -> None:
        self.result = result
        self.calls: list[tuple[list[str], str]] = []
        self.stopped = False

    def exec(self, cmd, *, workdir="/", env=None):
        self.calls.append((list(cmd), workdir))
        return self.result

    def stop(self) -> None:
        self.stopped = True

    def start(self) -> None:
        pass


def test_host_executor_runs_real_command(tmp_path: Path):
    result = HostCommandExecutor().execute(
        f'"{sys.executable}" -c "print(123)"', cwd=tmp_path, timeout_s=10, max_bytes=1024
    )
    assert result.returncode == 0
    assert b"123" in result.stdout


def test_make_executor_modes(tmp_path: Path):
    assert isinstance(make_executor("host", tmp_path), HostCommandExecutor)
    assert isinstance(make_executor("sandbox", tmp_path), SandboxCommandExecutor)
    with pytest.raises(ExecutionError, match="Unsupported"):
        make_executor("bogus", tmp_path)


def test_make_executor_auto_fails_closed_without_docker(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("codeagent.execution.is_docker_available", lambda: False)
    with pytest.raises(ExecutionError, match="Docker is not available"):
        make_executor("auto", tmp_path)


def test_make_executor_auto_uses_sandbox_when_docker_available(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("codeagent.execution.is_docker_available", lambda: True)
    assert isinstance(make_executor("auto", tmp_path), SandboxCommandExecutor)


def test_sandbox_executor_wraps_timeout_and_workdir(tmp_path: Path):
    fake = FakeSandbox(ContainerExecResult(exit_code=0, stdout=b"ok\n", stderr=b""))
    executor = SandboxCommandExecutor(tmp_path, sandbox=fake)  # type: ignore[arg-type]
    result = executor.execute("echo hi", cwd=tmp_path, timeout_s=2.5, max_bytes=1024)
    assert result.returncode == 0
    assert result.stdout == b"ok\n"
    assert fake.calls[0][1] == "/workspace"
    assert fake.calls[0][0][:3] == ["timeout", "--signal=KILL", "3"]
    assert "echo hi" in fake.calls[0][0][-1]


@pytest.mark.parametrize("code", [124, 137])
def test_sandbox_executor_timeout_exit_is_killed(tmp_path: Path, code: int):
    fake = FakeSandbox(ContainerExecResult(exit_code=code, stdout=b"", stderr=b""))
    executor = SandboxCommandExecutor(tmp_path, sandbox=fake)  # type: ignore[arg-type]
    result = executor.execute("sleep 99", cwd=tmp_path, timeout_s=1, max_bytes=100)
    assert result.killed is True


def test_sandbox_executor_caps_output_and_marks_truncated(tmp_path: Path):
    fake = FakeSandbox(ContainerExecResult(exit_code=0, stdout=b"x" * 100, stderr=b"y" * 100))
    executor = SandboxCommandExecutor(tmp_path, sandbox=fake)  # type: ignore[arg-type]
    result = executor.execute("cat", cwd=tmp_path, timeout_s=5, max_bytes=50)
    assert len(result.stdout) == 50
    assert result.truncated is True


def test_sandbox_executor_offline_simulation(tmp_path: Path):
    sandbox = DockerSandbox(offline=True)
    sandbox.start()
    executor = SandboxCommandExecutor(tmp_path, sandbox=sandbox)
    result = executor.execute("echo hi", cwd=tmp_path, timeout_s=5, max_bytes=1024)
    assert result.returncode == 0
    assert b"[simulated]" in result.stdout


def test_registry_delegates_run_to_injected_executor(tmp_path: Path):
    class FakeExecutor:
        def __init__(self) -> None:
            self.seen = None

        def execute(self, command, *, cwd, timeout_s, max_bytes):
            self.seen = (command, cwd, timeout_s, max_bytes)
            return CommandResult(returncode=0, stdout=b"fake-out")

        def close(self) -> None:
            pass

    fake = FakeExecutor()
    registry = CoreToolRegistry(tmp_path, executor=fake)  # type: ignore[arg-type]
    result = registry.execute("run", {"command": "echo fake"})
    assert not result.is_error
    assert "fake-out" in result.output
    assert fake.seen is not None
    assert fake.seen[0] == "echo fake"


def test_docker_sandbox_accepts_volumes():
    sandbox = DockerSandbox(
        offline=True, volumes={"/tmp/repo": {"bind": "/workspace", "mode": "rw"}}
    )
    assert sandbox._volumes["/tmp/repo"]["bind"] == "/workspace"
