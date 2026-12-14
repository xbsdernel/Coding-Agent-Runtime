#!/usr/bin/env python3
"""EXP-002 real-model baseline driver (ISS-050).

Executes the pre-registered EXP-002 matrix (8 micro-suite tasks x seeds,
single arm) through ExperimentRunner against a real OpenAI-compatible
model server. Refuses to run when the server is unreachable: no fabricated
measurements. See experiments/EXP-002-real-model-baseline.md.

Usage:
    python scripts/run_exp002.py --base-url http://127.0.0.1:8000 \
        --execution sandbox --out-dir runs/exp002
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx  # noqa: E402

from codeagent.adapters import HttpModelAdapter  # noqa: E402
from codeagent.client import AsyncChatClient  # noqa: E402
from codeagent.execution import make_executor  # noqa: E402
from codeagent.experiment_runner import EpisodeSpec, ExperimentRunner  # noqa: E402
from codeagent.sandbox import sandbox_limits_to_config  # noqa: E402
from codeagent.schemas import ExperimentConfig  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SUITE_DIR = ROOT / "micro_suite"

# Frozen pre-registered config (hash in the experiment note).
EXP002_CONFIG: dict = {
    "experiment_id": "EXP-002",
    "model_name": "Qwen/Qwen2.5-Coder-7B-Instruct",
    "temperature": 0.0,
    "seed": 0,
    "max_steps": 30,
    "max_tokens": 100000,
    "context_policy": "full_history",
    "tools_enabled": ["view", "search", "edit", "run", "submit", "patch", "outline"],
}


def _check_server(base_url: str) -> None:
    try:
        resp = httpx.get(f"{base_url.rstrip('/')}/health", timeout=3)
    except httpx.HTTPError as exc:
        raise ConnectionError(
            f"model server unreachable at {base_url}: {exc}; "
            "EXP-002 execution is gated on a reachable server (see note §4)"
        ) from exc
    if resp.status_code >= 400:
        raise ConnectionError(f"model server health check failed: HTTP {resp.status_code}")


async def run_exp002(
    out_dir: Path,
    *,
    base_url: str = "http://127.0.0.1:8000",
    execution: str = "sandbox",
    seeds: tuple[int, ...] = (0, 1, 2),
    task_ids: list[str] | None = None,
) -> dict:
    """Run the EXP-002 matrix; raises ConnectionError if server is down."""
    _check_server(base_url)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((SUITE_DIR / "manifest.json").read_text(encoding="utf-8"))
    entries = [t for t in manifest["tasks"] if task_ids is None or t["id"] in task_ids]
    config = ExperimentConfig.model_validate(EXP002_CONFIG)

    specs: list[EpisodeSpec] = []
    for entry in entries:
        entry_dir = SUITE_DIR / entry["id"]
        prompt = (entry_dir / "issue.md").read_text(encoding="utf-8")
        for seed in seeds:
            specs.append(
                EpisodeSpec(
                    task_id=entry["id"],
                    arm="baseline",
                    seed=seed,
                    config=config,
                    workspace_source=entry_dir / "repo",
                    prompt=prompt,
                )
            )

    async with AsyncChatClient(base_url=base_url) as client:

        def model_factory(cfg: ExperimentConfig) -> HttpModelAdapter:
            return HttpModelAdapter(client, cfg.model_name, temperature=cfg.temperature)

        def executor_factory(workspace: Path, cfg: ExperimentConfig):  # noqa: ANN202
            return make_executor(
                execution,
                workspace,
                config=sandbox_limits_to_config(cfg.sandbox_limits),
            )

        runner = ExperimentRunner(
            results_db=out_dir / "results.duckdb",
            work_root=out_dir / "work",
            trace_dir=out_dir / "traces",
            manifest_id="micro-suite-v1",
            model_factory=model_factory,
            executor_factory=executor_factory,
        )
        summary = await runner.run_matrix(specs)

    result = {
        "experiment": "EXP-002",
        "scheduled": summary.scheduled,
        "executed": summary.executed,
        "skipped_resumed": summary.skipped_resumed,
        "failed_episodes": summary.failed_episodes,
        "rows_persisted": summary.rows_persisted,
        "reconciled": summary.reconciled,
        "outcomes": [
            {
                "task_id": o.task_id,
                "seed": o.seed,
                "outcome": o.outcome,
                "stop_reason": o.stop_reason,
                "config_hash": o.config_hash,
            }
            for o in summary.outcomes
        ],
    }
    (out_dir / "summary.json").write_text(
        json.dumps(result, indent=2, sort_keys=True), encoding="utf-8"
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="EXP-002 real-model baseline (pre-registered)")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--execution", default="sandbox", choices=["auto", "sandbox", "host"])
    parser.add_argument("--out-dir", default="runs/exp002")
    parser.add_argument("--seeds", default="0,1,2", help="Comma-separated seeds")
    args = parser.parse_args()
    seeds = tuple(int(s) for s in args.seeds.split(",") if s.strip())
    try:
        result = asyncio.run(
            run_exp002(
                Path(args.out_dir), base_url=args.base_url, execution=args.execution, seeds=seeds
            )
        )
    except ConnectionError as exc:
        print(f"ERROR: {exc}")
        raise SystemExit(1) from exc
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
