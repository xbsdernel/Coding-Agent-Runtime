"""Real-Docker integration tests (ISS-044).

Skipped unless a Docker daemon AND the docker-py library are available.
Run locally with:  pytest -m docker tests/test_sandbox_integration.py
"""

from __future__ import annotations

from pathlib import Path

import pytest

from codeagent.execution import SandboxCommandExecutor
from codeagent.sandbox import is_docker_available

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(not is_docker_available(), reason="Docker daemon unavailable"),
]


def test_sandbox_executor_echo_and_stderr(tmp_path: Path):
    (tmp_path / "a.txt").write_text("hello\n")
    executor = SandboxCommandExecutor(tmp_path)
    try:
        result = executor.execute(
            "cat a.txt; echo oops >&2", cwd=tmp_path, timeout_s=10, max_bytes=4096
        )
    finally:
        executor.close()
    assert result.returncode == 0
    assert b"hello" in result.stdout
    assert b"oops" in result.stderr


def test_sandbox_executor_bind_mount_write(tmp_path: Path):
    executor = SandboxCommandExecutor(tmp_path)
    try:
        result = executor.execute(
            "echo made > made.txt", cwd=tmp_path, timeout_s=10, max_bytes=1024
        )
    finally:
        executor.close()
    assert result.returncode == 0
    assert (tmp_path / "made.txt").read_text(encoding="utf-8").strip() == "made"


def test_sandbox_executor_timeout_kills(tmp_path: Path):
    executor = SandboxCommandExecutor(tmp_path)
    try:
        result = executor.execute("sleep 30", cwd=tmp_path, timeout_s=1, max_bytes=1024)
    finally:
        executor.close()
    assert result.killed is True


def test_sandbox_reset_fresh_clears_container_state(tmp_path: Path):
    from codeagent.sandbox import DockerSandbox

    (tmp_path / "a.txt").write_text("hello\n")
    sandbox = DockerSandbox(offline=False)
    sandbox.start()
    try:
        first = sandbox.exec(
            ["sh", "-lc", "echo state > /tmp/state.txt && cat /tmp/state.txt"], workdir="/"
        )
        assert b"state" in first.stdout
        sandbox.reset_fresh()
        second = sandbox.exec(
            ["sh", "-lc", "cat /tmp/state.txt 2>/dev/null || echo gone"], workdir="/"
        )
        assert b"gone" in second.stdout
    finally:
        sandbox.stop()


def test_sandbox_executor_no_leaked_containers(tmp_path: Path):
    import docker as docker_lib

    client = docker_lib.from_env()
    before = {c.id for c in client.containers.list(all=True)}
    executor = SandboxCommandExecutor(tmp_path)
    try:
        executor.execute("echo hi", cwd=tmp_path, timeout_s=10, max_bytes=1024)
    finally:
        executor.close()
    after = {c.id for c in client.containers.list(all=True)}
    assert after <= before


def test_sandbox_candidate_escape_attempts_cannot_touch_host(tmp_path: Path):
    """ISS-048: hostile candidate code writes only inside the disposable container."""
    host_sentinel = tmp_path.parent / "host_escape_sentinel.txt"
    host_sentinel.unlink(missing_ok=True)
    executor = SandboxCommandExecutor(tmp_path)
    try:
        result = executor.execute(
            "echo escaped > /tmp/container_only.txt; "
            "echo escaped > ../host_escape_sentinel.txt; "
            "echo inside > inside.txt",
            cwd=tmp_path,
            timeout_s=10,
            max_bytes=1024,
        )
    finally:
        executor.close()
    assert result.returncode == 0
    # Inside the bind-mounted workspace: visible on host (by design).
    assert (tmp_path / "inside.txt").exists()
    # Outside /workspace in the container: never reaches the host.
    assert not host_sentinel.exists()


def test_sandbox_executor_network_disabled(tmp_path: Path):
    executor = SandboxCommandExecutor(tmp_path)
    try:
        result = executor.execute(
            "python3 -c \"import socket; socket.create_connection(('8.8.8.8', 53), timeout=2)\"",
            cwd=tmp_path,
            timeout_s=10,
            max_bytes=4096,
        )
    finally:
        executor.close()
    assert result.returncode != 0
