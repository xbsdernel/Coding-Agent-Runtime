#!/usr/bin/env python3
"""Demo multi-episode matrix over the golden cassette (ISS-049).

Replays tests/golden/cassette.json for 2 seeds x 2 context-policy arms
through ExperimentRunner -- no model server needed. This exercises runner
semantics (resume, persistence, reconciliation); it is not an experiment
result. Outputs land under runs/matrix-demo/ (git-ignored).

Usage:
    python scripts/run_matrix.py [--out-dir runs/matrix-demo] [--execution host]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from codeagent.execution import HostCommandExecutor, make_executor  # noqa: E402
from codeagent.experiment_runner import EpisodeSpec, ExperimentRunner  # noqa: E402
from codeagent.replay import Cassette, ReplayModel  # noqa: E402
from codeagent.schemas import ExperimentConfig  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _arm_config(policy: str) -> ExperimentConfig:
    return ExperimentConfig.model_validate(
        {
            "experiment_id": "matrix-demo",
            "model_name": "golden-replay",
            "temperature": 0.0,
            "seed": 0,
            "max_steps": 10,
            "context_policy": policy,
            "tools_enabled": ["view", "submit"],
        }
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay golden cassette as a runner matrix")
    parser.add_argument("--out-dir", default="runs/matrix-demo")
    parser.add_argument("--execution", default="host", choices=["host", "sandbox", "auto"])
    args = parser.parse_args()
    out = Path(args.out_dir)
    source = out / "source"
    source.mkdir(parents=True, exist_ok=True)
    (source / "a.py").write_text("x = 1\n", encoding="utf-8")
    cassette = Cassette.load(ROOT / "tests" / "golden" / "cassette.json")

    def model_factory(config: ExperimentConfig):  # noqa: ANN202 - returns ReplayModel
        return ReplayModel(cassette)

    def executor_factory(workspace: Path, config: ExperimentConfig):  # noqa: ANN202
        if args.execution == "host":
            return HostCommandExecutor()
        return make_executor(args.execution, workspace)

    runner = ExperimentRunner(
        results_db=out / "results.duckdb",
        work_root=out / "work",
        trace_dir=out / "traces",
        manifest_id="golden-v1",
        model_factory=model_factory,
        executor_factory=executor_factory,
    )
    specs = [
        EpisodeSpec("golden", arm, seed, _arm_config(policy), source)
        for arm, policy in (("full", "full_history"), ("chunked", "chunked_masking"))
        for seed in (0, 1)
    ]
    summary = asyncio.run(runner.run_matrix(specs))
    print(
        json.dumps(
            {
                "scheduled": summary.scheduled,
                "executed": summary.executed,
                "skipped_resumed": summary.skipped_resumed,
                "failed_episodes": summary.failed_episodes,
                "rows_persisted": summary.rows_persisted,
                "reconciled": summary.reconciled,
                "outcomes": [
                    {
                        "arm": o.arm,
                        "seed": o.seed,
                        "outcome": o.outcome,
                        "stop_reason": o.stop_reason,
                        "skipped": o.skipped,
                    }
                    for o in summary.outcomes
                ],
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
