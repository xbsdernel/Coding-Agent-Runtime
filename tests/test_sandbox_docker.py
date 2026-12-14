"""Tests for ISS-044: real Docker path via stubbed docker-py client (no daemon)."""

from __future__ import annotations

import sys
import types
from typing import Any

from codeagent.sandbox import DockerSandbox, SandboxConfig


class StubContainer:
    def __init__(
        self, exit_code: int = 0, stdout: bytes | None = b"out", stderr: bytes | None = b"err"
    ) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.exec_calls: list[dict[str, Any]] = []

    def exec_run(self, cmd: Any, **kwargs: Any) -> tuple[int, tuple[bytes | None, bytes | None]]:
        self.exec_calls.append({"cmd": cmd, **kwargs})
        return self.exit_code, (self.stdout, self.stderr)

    def stop(self, timeout: int = 5) -> None:
        pass

    def remove(self, force: bool = False) -> None:
        pass


def _sandbox_with(container: StubContainer) -> DockerSandbox:
    sandbox = DockerSandbox(SandboxConfig(), offline=False)
    sandbox._container = container
    return sandbox


def test_exec_real_demuxes_stdout_and_stderr():
    container = StubContainer(exit_code=3, stdout=b"hello", stderr=b"oops")
    sandbox = _sandbox_with(container)
    result = sandbox.exec(["echo", "hi"], workdir="/workspace")
    assert result.exit_code == 3
    assert result.stdout == b"hello"
    assert result.stderr == b"oops"
    assert container.exec_calls[0]["demux"] is True
    assert container.exec_calls[0]["workdir"] == "/workspace"


def test_exec_real_handles_none_streams():
    container = StubContainer(exit_code=0, stdout=None, stderr=None)
    result = _sandbox_with(container).exec(["true"], workdir="/")
    assert result.stdout == b""
    assert result.stderr == b""


def test_executor_aligns_container_user_with_host_on_posix(monkeypatch: Any, tmp_path: Any):
    import codeagent.execution as execution

    captured: dict[str, Any] = {}

    class FakeSandbox:
        def __init__(self, config: Any, volumes: Any = None) -> None:
            captured["config"] = config
            captured["volumes"] = volumes

        def start(self) -> None:
            pass

        def exec(self, cmd: Any, **kwargs: Any) -> Any:
            from codeagent.sandbox import ContainerExecResult

            return ContainerExecResult(exit_code=0, stdout=b"ok")

        def stop(self) -> None:
            pass

    executor = execution.SandboxCommandExecutor(tmp_path)
    monkeypatch.setattr(execution.os, "name", "posix")
    monkeypatch.setattr(execution.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(execution.os, "getgid", lambda: 1000, raising=False)
    monkeypatch.setattr(execution, "DockerSandbox", FakeSandbox)
    executor.execute("true", cwd=tmp_path, timeout_s=5, max_bytes=10)
    assert captured["config"].user == "1000:1000"


def test_executor_respects_explicit_user(monkeypatch: Any, tmp_path: Any):
    import codeagent.execution as execution

    captured: dict[str, Any] = {}

    class FakeSandbox:
        def __init__(self, config: Any, volumes: Any = None) -> None:
            captured["config"] = config

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    monkeypatch.setattr(execution, "DockerSandbox", FakeSandbox)
    executor = execution.SandboxCommandExecutor(tmp_path, config=SandboxConfig(user="agent"))
    executor._ensure_sandbox()
    assert captured["config"].user == "agent"


def test_executor_remounts_when_workspace_changes(monkeypatch: Any, tmp_path: Any):
    import codeagent.execution as execution
    from codeagent.sandbox import ContainerExecResult

    created: list[dict[str, Any]] = []

    class FakeSandbox:
        def __init__(self, config: Any, volumes: Any = None) -> None:
            created.append({"config": config, "volumes": volumes})
            self.stopped = False

        def start(self) -> None:
            pass

        def exec(self, cmd: Any, **kwargs: Any) -> Any:
            return ContainerExecResult(exit_code=0, stdout=b"ok")

        def stop(self) -> None:
            self.stopped = True

    monkeypatch.setattr(execution, "DockerSandbox", FakeSandbox)
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    executor = execution.SandboxCommandExecutor(ws1)
    executor.execute("true", cwd=ws1, timeout_s=5, max_bytes=10)
    executor.execute("true", cwd=ws1, timeout_s=5, max_bytes=10)
    assert len(created) == 1
    executor.execute("true", cwd=ws2, timeout_s=5, max_bytes=10)
    assert len(created) == 2
    assert str(ws2.resolve()) in created[1]["volumes"]


def test_start_real_passes_limits_and_volumes(monkeypatch: Any):
    recorded: dict[str, Any] = {}
    stub_container = StubContainer()

    class Containers:
        def run(self, image: str, **kwargs: Any) -> StubContainer:
            recorded["image"] = image
            recorded.update(kwargs)
            return stub_container

    fake_client = types.SimpleNamespace(containers=Containers())
    fake_docker = types.ModuleType("docker")
    fake_docker.from_env = lambda: fake_client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "docker", fake_docker)

    cfg = SandboxConfig(
        memory_limit_mb=512, cpu_quota=100_000, pids_limit=32, network_disabled=True
    )
    sandbox = DockerSandbox(
        cfg,
        offline=False,
        volumes={"/tmp/repo": {"bind": "/workspace", "mode": "rw"}},
    )
    sandbox._start_real()
    assert recorded["image"] == "python:3.12-slim"
    assert recorded["mem_limit"] == "512m"
    assert recorded["cpu_quota"] == 100_000
    assert recorded["pids_limit"] == 32
    assert recorded["network_disabled"] is True
    assert recorded["volumes"] == {"/tmp/repo": {"bind": "/workspace", "mode": "rw"}}
    assert recorded["security_opt"] == ["no-new-privileges"]
    assert sandbox._container is stub_container
