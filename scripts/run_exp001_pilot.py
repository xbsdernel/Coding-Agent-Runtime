#!/usr/bin/env python3
"""EXP-001 pipeline pilot driver (ISS-045).

Runs 1 live episode against the deterministic mock server and 2 replays of
the golden cassette through the real CLI, persisting every episode to a
DuckDB result store, then prints a JSON summary. Infrastructure pilot only:
no model-quality claims (see experiments/EXP-001-pilot-pipeline.md).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
from http.server import HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from codeagent.schemas import ExperimentConfig  # noqa: E402
from codeagent.store import ResultStore  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _cli_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    return env


def _run_cli(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "codeagent.cli", *args],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=_cli_env(),
        timeout=180,
        check=False,
    )


def _workspace(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "a.py").write_text("x = 1\n", encoding="utf-8")
    return path


def run_pilot(out_dir: Path) -> dict:
    """Execute the 3-episode pilot into `out_dir`; return the summary dict."""
    from mock_server import MockOpenAIHandler

    out_dir.mkdir(parents=True, exist_ok=True)
    config = ExperimentConfig(
        experiment_id="EXP-001",
        model_name="mock-server",
        temperature=0.0,
        seed=0,
        max_steps=10,
        context_policy="full_history",
    )
    config_hash = config.compute_hash()
    config.config_hash = config_hash
    config_path = out_dir / "experiment.json"
    config_path.write_text(
        json.dumps(config.model_dump(), indent=2, sort_keys=True), encoding="utf-8"
    )

    server = HTTPServer(("127.0.0.1", 0), MockOpenAIHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    db_path = out_dir / "results.duckdb"
    traces: dict[str, str] = {}
    try:
        # Arm A: live run against the mock server (expected: stalled, prose only).
        ws_live = _workspace(out_dir / "ws-live")
        live_trace = out_dir / "live.jsonl"
        live = _run_cli(
            [
                "run",
                "--prompt",
                "EXP-001 live pilot prompt",
                "--workspace",
                str(ws_live),
                "--base-url",
                f"http://127.0.0.1:{port}",
                "--execution",
                "host",
                "--experiment-config",
                str(config_path),
                "--trace",
                str(live_trace),
                "--results-db",
                str(db_path),
                "--task-id",
                "exp001-live",
                "--arm",
                "mock",
                "--manifest-id",
                "golden-v1",
            ]
        )
        traces["live_exit_code"] = str(live.returncode)
        if live_trace.exists():
            traces["live_trace"] = str(live_trace)

        # Arm B: two golden replays; second compares against the first.
        cassette = ROOT / "tests" / "golden" / "cassette.json"
        replay_args: list[list[str]] = []
        for label in ("replay1", "replay2"):
            ws = _workspace(out_dir / f"ws-{label}")
            trace = out_dir / f"{label}.jsonl"
            args = [
                "replay",
                "--cassette",
                str(cassette),
                "--workspace",
                str(ws),
                "--trace",
                str(trace),
                "--results-db",
                str(db_path),
                "--task-id",
                "exp001-replay",
                "--arm",
                "golden-replay",
                "--manifest-id",
                "golden-v1",
            ]
            if label == "replay2":
                args += ["--compare", str(out_dir / "replay1.jsonl")]
            replay_args.append(args)
            proc = _run_cli(args)
            traces[f"{label}_exit_code"] = str(proc.returncode)
            traces[f"{label}_output_tail"] = proc.stdout[-300:] + proc.stderr[-300:]
    finally:
        server.shutdown()

    with ResultStore(db_path) as store:
        rows = store.rows()
        by_reason = store.query(
            "SELECT stop_reason, COUNT(*) AS n FROM result_rows "
            "GROUP BY stop_reason ORDER BY stop_reason"
        )

    summary = {
        "experiment": "EXP-001",
        "config_hash": config_hash,
        "episodes_run": 3,
        "rows_persisted": len(rows),
        "by_stop_reason": {r["stop_reason"]: r["n"] for r in by_reason},
        "rows": [
            {
                "task_id": r.task_id,
                "arm": r.arm,
                "outcome": r.outcome,
                "stop_reason": r.stop_reason.value,
                "prompt_tokens": r.prompt_tokens,
                "cached_tokens": r.cached_tokens,
                "completion_tokens": r.completion_tokens,
                "cost_usd": r.cost_usd,
                "config_hash": r.config_hash,
            }
            for r in rows
        ],
        "traces": traces,
        "replays_identical_rows": (
            len(rows) == 3
            and rows[1].prompt_tokens == rows[2].prompt_tokens
            and rows[1].outcome == rows[2].outcome == "pass"
        ),
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="EXP-001 pipeline pilot (mock + replay)")
    parser.add_argument("--out-dir", default="runs/exp001")
    args = parser.parse_args()
    summary = run_pilot(Path(args.out_dir))
    print(json.dumps(summary, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
