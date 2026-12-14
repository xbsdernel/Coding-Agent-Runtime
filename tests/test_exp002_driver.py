"""Smoke tests for the EXP-002 driver wiring (ISS-050).

Mock-server episodes measure plumbing only -- never model quality. The
driver must refuse to run against an unreachable server.
"""

from __future__ import annotations

import sys
import threading
from http.server import HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from run_exp002 import run_exp002  # noqa: E402


def test_driver_refuses_unreachable_server(tmp_path: Path):
    with pytest.raises(ConnectionError, match="unreachable"):
        import asyncio

        asyncio.run(run_exp002(tmp_path / "out", base_url="http://127.0.0.1:9", execution="host"))


async def test_driver_wiring_with_mock_server(tmp_path: Path):
    from mock_server import MockOpenAIHandler

    server = HTTPServer(("127.0.0.1", 0), MockOpenAIHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = await run_exp002(
            tmp_path / "out",
            base_url=f"http://127.0.0.1:{server.server_address[1]}",
            execution="host",
            seeds=(0,),
            task_ids=["01-sum-first-n"],
        )
    finally:
        server.shutdown()
    assert result["scheduled"] == 1
    assert result["rows_persisted"] == 1
    assert result["reconciled"] is True
    outcome = result["outcomes"][0]
    # Mock emits prose only -> stalled. Plumbing proof, not a model result.
    assert outcome["stop_reason"] == "stalled"
    assert outcome["outcome"] == "fail"
    assert outcome["config_hash"]
