# Experiment Note: EXP-001 — Pipeline Pilot (Infrastructure Only)

- **Date:** 2026-12-14
- **Author:** Mohamed Hussien
- **Target Stage / Issue:** P4 pilot / ISS-045 (#91)

> **Pre-Execution Gate:** The **Hypothesis** and **Stop Rule** sections below were
> written before the pilot run. Results were filled in afterwards from
> `scripts/run_exp001_pilot.py` output. This pilot makes **no model-quality
> claims**: the live arm uses the deterministic mock server and the replay arm
> uses a recorded cassette.

---

## 1. Hypothesis

The end-to-end experiment pipeline (CLI `run`/`replay` → trace → `ResultStore`
→ aggregate query) works deterministically without a real model:

- **H1 (replay determinism):** Two replays of the golden cassette
  (`tests/golden/cassette.json`) into fresh workspaces produce traces with
  **zero divergences** (`compare_traces == []`) and identical `ResultRow`
  token/outcome fields.
- **H2 (persistence completeness):** Every episode — the live mock run and both
  replays — appends **exactly one** `ResultRow`, and store aggregates
  (count per stop reason) match the traces.
- **H3 (mock limitation, expected):** The mock server emits prose with no tool
  calls, so the live episode ends `stalled` after `stall_window` consecutive
  text-only turns. This documents that the mock server cannot stand in for
  model-quality experiments (cf. the vacuous ISS-017 nondeterminism result on
  the same mock).

Primary metric: divergences between the two replay traces (H1) and persisted
row count vs episodes run (H2). Baseline: expectations above; any deviation
refutes the corresponding hypothesis.

## 2. Stop Rule

- Maximum episodes: **3** (1 live mock run + 2 replays of one cassette).
- Maximum tokens: bounded by budget flags / config (`max_tokens=100000`,
  `max_steps=10` per episode); cost ceiling **$0** (mock/replay, no paid calls).
- Circuit breaker: abort and report failure if any episode fails to persist
  its row, if replay traces diverge, or if the mock server does not respond.
- No early success stopping: all 3 episodes run unless the circuit breaker fires.

## 3. Config Hash

- **Experiment Config Hash:** `4116c3d281d368f3ed465a3976d42f5d36326f2e921c0556abc4f66726f3beba`
  (computed by the pilot driver from the frozen config; deterministic because
  pilot workspaces are non-git, so `git_commit` stamps empty. The live row
  carries this hash; replay rows carry `""` because `--experiment-config` is
  currently wired only into `codeagent run`, not `replay` — a known gap.)
- **Git Commit SHA:** pilot branch `feat/045-exp001-pilot` (see PR for ISS-045)
- **Active Task Split / Manifest ID:** golden cassette fixture
  (`tests/golden/`), workspace `a.py` fixture; micro-suite not used as agent
  workspace in this infrastructure pilot
- **Key Parameters:**
  - `model_name`: `mock-server` (live arm; mock ignores it)
  - `temperature`: `0.0`
  - `context_policy`: `full_history`
  - `max_steps`: `10`
  - `seed`: `0`

## 4. Result

Executed by `scripts/run_exp001_pilot.py` (3 episodes, stop rule respected;
no circuit breaker fired; $0 paid — mock/replay only).

| Episode | Arm | Stop reason | Outcome | Prompt | Cached | Completion | Cost (recorded) |
|---|---|---|---|---:|---:|---:|---:|
| 1 | `mock` (live, mock server) | `stalled` | fail | 57 | 16 | 27 | 0.0 |
| 2 | `golden-replay` (replay 1) | `submitted` | pass | 22 | 10 | 8 | 0.002 |
| 3 | `golden-replay` (replay 2, `--compare`) | `submitted` | pass | 22 | 10 | 8 | 0.002 |

- **H1 supported:** replay 2 exited 0 with `Replay matches recorded trace:
  0 divergences`, and both replay rows are identical in outcome and token
  counts (22 prompt / 10 cached / 8 completion).
- **H2 supported:** 3/3 episodes persisted exactly one row each; store
  aggregate `by_stop_reason = {stalled: 1, submitted: 2}` matches the traces.
- **H3 supported (expected):** the live mock episode ended `stalled` after
  3 prose-only turns (57 prompt tokens over 3 turns). This is a property of
  the mock server, **not** evidence about any model's coding ability.

Known gap exposed by the pilot: replay rows have empty `config_hash`
(`--experiment-config` is run-only). Follow-up candidate, not a pilot failure.

## 5. Decision

- **Infrastructure claims (proven):** CLI `run` (live HTTP → mock) and CLI
  `replay` (twice, with `--compare`) → traces → `ResultStore` persistence →
  SQL aggregates all work end-to-end and deterministically for replays.
- **Not proven / not claimed:** anything about model quality, resolve rates,
  or real-model tool-call behaviour. The mock emits no tool calls and the
  replay arm replays a recording; neither measures a model.
- **EXP-002 preconditions (real-model baseline):** (1) GPU/model server
  available via `scripts/serve.sh` with prefix caching; (2) Docker daemon
  verified (ISS-044 integration tests pass on the host) so episodes can run
  sandboxed instead of `--execution host`; (3) wire `--experiment-config`
  into `replay` (or accept empty replay hashes explicitly); (4) pre-register
  sample sizes using `codeagent.stats` power/cluster considerations on the
  micro-suite or a SWE-bench-style split (`split_tasks` manifest);
  (5) replace the simulated ISS-010/ISS-017 methodology with real-model runs
  before citing tool-mode or nondeterminism results.
