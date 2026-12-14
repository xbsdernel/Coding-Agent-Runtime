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
