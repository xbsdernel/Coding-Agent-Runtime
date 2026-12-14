# Coding-Agent Runtime

> A modular, reproducible execution runtime and statistical evaluation harness for autonomous software-engineering agents.

---

## Overview

**Coding-Agent Runtime** is an infrastructure framework designed to run, trace, and rigorously evaluate LLM-based autonomous coding agents on issue-resolution benchmarks. The platform provides a Docker-sandboxed execution boundary (fail-closed by default in the CLI), cache-aware context management, deterministic golden-trace replay, and a statistically sound evaluation pipeline.

---

## Architecture

```
┌────────────────────────────────────────────────────────────────┐
│                 Experiment Runner                              │
│       (Tasks × Seeds × Arms, Resume, Budgets)                  │
└──────────────────────────┬─────────────────────────────────────┘
                           │
                           ▼
┌────────────────────────────────────────────────────────────────────────────┐
│                          Agent Loop Core                                   │
│                                                                            │
│  ┌────────────────────┐  ┌───────────────────────┐  ┌───────────────────┐  │
│  │  State Machine     │  │  Context Policy Engine │  │  Hooks (Plan,    │  │
│  │  (Step/Token/Cost  │◄►│  (Full / Rolling /    │◄►│  Verify, Tamper) │  │
│  │   Budgets)         │  │   Chunked Masking)    │  │                  │  │
│  └────────┬───────────┘  └───────────────────────┘  └──────────────────┘  │
└───────────┼───────────────────────────────────────────────┬────────────────┘
            │                                               │
            ▼                                               ▼
┌───────────────────────┐                     ┌───────────────────────────┐
│   Inference Adapter   │                     │    Sandboxed Runtime      │
│  • Async HTTP + Retry │                     │  • Docker SDK Containers  │
│  • Multi-Mode Parsing │                     │  • Process Tree Signals   │
│  • Cached-Token Accnt │                     │  • cgroup v2 Limits       │
└───────────┬───────────┘                     └─────────────┬─────────────┘
            │                                               │
            ▼                                               ▼
┌───────────────────────┐                     ┌───────────────────────────┐
│   Local Model Server  │                     │  Isolated Repo Workspace  │
│  (vLLM / SGLang)      │                     │  (Tests, Patches, Diffs)  │
└───────────────────────┘                     └───────────────────────────┘
            │                                               │
            └───────────────────┬───────────────────────────┘
                                │ Emits Events
                                ▼
┌────────────────────────────────────────────────────────────────────────────┐
│                      Observability & Persistence                           │
│  • Append-Only JSONL Traces  • DuckDB Result Store  • Parquet Export       │
└────────────────────────────────────────────────────────────────────────────┘
```

---

## Key Features

### Agent Loop & Budgets
- Finite state machine with explicit states: `awaiting_model`, `executing_tool`, `submitted`, `budget_exhausted`, `stalled`, `errored`.
- Multi-dimensional budgets: step count, total tokens, wall-clock time, estimated cost.
- Stall detection for repeated actions, oscillating edits, and no-op steps.

### Prefix-Cache-Aware Context Policies
- **Full History:** Complete context retention.
- **Rolling Masking:** Retains last *k* observations, replaces older ones with deterministic placeholders.
- **Chunked Masking:** Masks in blocks of *N* steps to preserve prefix cache between boundaries.
- Cached-token accounting from provider usage payloads (OpenAI and DeepSeek shapes). There is no Prometheus exporter; engine counters are not scraped.

### Sandbox Execution
- Process-group management with SIGTERM → grace → SIGKILL escalation (host runner).
- Docker containers with networking disabled by default, cgroup v2 limits, `no_new_privileges`, and a single read-write `/workspace` bind mount of a disposable workspace copy. The CLI defaults to fail-closed (`--execution auto`); host execution is an explicit trusted-only opt-in.
- Sandbox behaviour is covered by stub-level tests in CI plus `docker`-marked integration tests that skip when no daemon is available. No prompt-injection evaluation suite exists yet.

### Deterministic Replay
- Cassette recording of model responses (tool execution is re-run against the workspace during replay).
- Zero-GPU CI regression testing against golden traces.
- Step-level divergence reporting.

### Tamper Defense
- SHA-256 content hashes on trace events.
- Patches touching grader-owned test files are flagged and stripped before grading/execution (diff-header filename matching; no AST analysis).

### Statistical Evaluation
- Unbiased `pass@k` and `pass^k` estimators with cluster-bootstrapped confidence intervals.
- Paired exact McNemar tests. (Holm-Bonferroni corrections and non-inferiority procedures are planned, not implemented.)
- Pre-registered experiment notes (EXP-001 infrastructure pilot executed; EXP-002 real-model baseline pre-registered, not yet executed).

---

## Tech Stack

| Layer | Technologies |
|---|---|
| **Language** | Python 3.11+, Pydantic v2, asyncio |
| **Inference** | vLLM / SGLang (OpenAI-compatible, launched externally via `scripts/serve.sh`); regex ChatML tokenizer (approximation, not model BPE) |
| **Sandbox** | Docker SDK for Python (optional `sandbox` extra), Linux cgroup v2, subprocess signals |
| **Tools** | ripgrep (when available), `git apply --check`, regex-based symbol outline |
| **Storage** | DuckDB result store with Parquet export, JSONL traces |
| **Observability** | JSONL tracing, CLI trace viewer, DuckDB aggregates (Prometheus/Streamlit planned, not implemented) |
| **Testing** | pytest, GitHub Actions (lockfile-pinned environments) |

---

## Project Structure

```
docs/                    # Loop, replay, context-policy, hooks, statistics docs
docs/decisions/          # Architecture Decision Records
experiments/             # Experiment notes (hypothesis → result)
reports/                 # Benchmark outputs and analysis
scripts/                 # Server launch, grading, trace viewer, reproduction
src/codeagent/
    adapters.py          # HTTP model adapter (+ cassette recording)
    agent_loop.py        # Agent-loop FSM, context policies, hooks
    cli.py               # Click CLI: run / replay / view-trace
    client.py            # Async chat-completions client with retries
    context.py           # Cache-aware context policies
    cost.py              # Cache-aware token cost model
    execution.py         # Host/sandbox command executors
    experiment_runner.py # Multi-episode runner (tasks x seeds x arms, resume)
    grader.py            # Patch grading and tamper defense
    hooks.py             # Plan / verify / tamper hooks
    replay.py            # Cassettes, replay model, divergence reporting
    runner.py            # Bounded process runner
    sandbox.py           # Docker sandbox wrapper
    schemas.py           # Frozen Pydantic schemas
    splitter.py          # Contamination-aware task splitting
    stats.py             # pass@k, pass^k, bootstrap CI, McNemar
    store.py             # DuckDB result store (Parquet export)
    task.py              # Benchmark task definitions
    tool_parser.py       # Multi-mode tool-call parsing + schema validation
    tools.py             # view / search / edit / run / submit / patch / outline
    trace.py             # Append-only JSONL trace writer/reader
    viewer.py            # Trace step/context report
tests/                   # Unit, integration, and CLI tests
pyproject.toml
```

---

## Getting Started

### Prerequisites
- Python 3.11+
- Docker Engine 24.0+ (for sandbox)
- NVIDIA GPU with 16GB+ VRAM (for model serving)

### Installation

```bash
git clone https://github.com/your-org/coding-agent-runtime.git
cd coding-agent-runtime
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.lock   # exact CI environment (ISS-051)
pip install --no-deps -e .
python scripts/check_lockfile.py  # verify pyproject ranges vs the lock
```

### Verify

```bash
codeagent --version
pytest -q
```

### Run an episode

```bash
# Live run against an OpenAI-compatible server; optionally record a cassette.
codeagent run \
  --prompt "Fix the failing test in calc.py" \
  --workspace ./scratch_repo \
  --base-url http://127.0.0.1:8000 \
  --model qwen2.5-coder-7b \
  --trace traces/run.jsonl \
  --cassette traces/run.cassette.json

# Replay the recording with no model server; diff against the original trace.
codeagent replay \
  --cassette traces/run.cassette.json \
  --workspace ./scratch_repo_copy \
  --trace traces/replay.jsonl \
  --compare traces/run.jsonl

# Render the step/context report.
codeagent view-trace --trace traces/run.jsonl --output reports/run.md
```

`run` and `replay` share budget flags (`--max-steps`, `--max-tokens`,
`--max-wallclock`, `--max-cost`) and `--context-policy`
(`full_history` / `rolling_masking` / `chunked_masking`).

`codeagent run --experiment-config FILE.json` freezes an
`ExperimentConfig` (budgets, sampling, context policy, sandbox limits,
hooks/tools) with explicit flags overriding file values; the config hash
is printed and persisted in result rows. `codeagent replay` accepts the
same `--experiment-config` flag, so replayed episodes carry the same
config provenance in the result store.

`run`/`replay --results-db PATH --task-id ID --arm LABEL --seed N
--manifest-id ID` append one `ResultRow` per episode to a DuckDB result
store (`submitted→pass`, `errored→error`, otherwise `fail`), including
errored episodes.

`codeagent run --execution {auto,sandbox,host}` (default `auto`) controls
how the `run` tool executes shell commands: `auto` uses the Docker sandbox
when available and fails closed otherwise, `sandbox` requires Docker, and
`host` is an explicit opt-in for trusted local use only.

### Grade the micro-suite with statistics

```bash
python scripts/grade_micro_suite.py \
  --suite-dir micro_suite \
  --output reports/micro_suite_results.csv \
  --stats-output reports/micro_suite_stats.json
```

The script writes the raw `repo,patch_type,verdict` CSV and a deterministic
JSON summary with per-patch-type `pass@1`, `pass^1`, and a seeded 95%
cluster-bootstrap CI over repos (see [`docs/statistics.md`](docs/statistics.md)).

CI runs a dedicated `eval-gate` job (ISS-040) on every PR: the committed
golden cassette in `tests/golden/` must replay deterministically through
the real tool registry, and the full micro-suite gold/trap grading script
must match expectations.

---

## Experimental Workflow & Research Standards

1. **Architecture Decision Records (ADRs):** Significant design decisions and frozen interfaces are documented in [`docs/decisions/`](docs/decisions/), initiated with [ADR 0001](docs/decisions/0001-record-decisions.md) and templated via [`docs/decisions/_template.md`](docs/decisions/_template.md).
2. **Pre-Registered Experiment Notes:** All experimental runs require pre-declared hypotheses and stop rules authored in [`experiments/_template.md`](experiments/_template.md) prior to execution, capturing exact configuration hashes and empirical results.
3. **Screening & Confirmatory Phases:** Dev-set successive halving is followed by pre-registered evaluation on held-out benchmark splits.

---

## Roadmap

Development follows a staged 7-phase plan:

| Phase | Focus | Status |
|---|---|---|
| P0 | Project scaffold, schemas, CI | ✅ Done |
| P1 | Model server, sandbox, tools, micro-suite | ✅ Done |
| P2 | Agent loop, replay, context policies, hooks | ✅ Done |
| P3 | Statistics, cost model, result store, CI gate | ✅ Done |
| P4 | Pilot, hardening, pre-registration | 🟡 In progress (EXP-001 done; EXP-002 pre-registered, execution blocked on model server/GPU) |
| P5 | Screening, main experiments, cost validation | ⬜ Planned |
| P6–P7 | Analysis, reporting, optional stretches | ⬜ Planned |

---

## License

Apache 2.0
