# Experiment Note: EXP-002 — Real-Model Baseline (Micro-Suite, Exploratory)

- **Date:** 2026-12-14 (pre-registration)
- **Author:** Mohamed Hussien
- **Target Stage / Issue:** P5 screening (first real-model baseline) / ISS-050 (#101)

> **Pre-Execution Gate:** Sections 1–3 below are the frozen pre-registration,
> written before any EXP-002 episode runs. **Execution status: NOT EXECUTED.**
> Prerequisites (model server, GPU memory, daemon) are unresolved — see §4.
> No model-quality results exist yet for this experiment; mock-based smoke
> tests of the driver are wiring checks only and are not results.

---

## 1. Hypothesis

With the runtime as of the pre-registration commit, Qwen2.5-Coder-7B-Instruct
served locally (vLLM, prefix caching on, temperature 0) executing real
episodes through the sandboxed runner will:

- **H1 (primary, exploratory):** submit patches that pass the authoritative
  tests on a majority of the 8 micro-suite tasks for at least one seed —
  reported as `pass@1` (per-task cluster bootstrap 95% CI over 8 tasks).
- **H2 (accounting):** provider-reported prompt/completion/cached-token
  totals reconcile with adapter accounting (cached tokens extracted,
  cost-at-zero-rates = 0 recorded; token totals are the primary quantity).
- **H3 (robustness):** no episode modifies files outside its disposable
  workspace copy, and the pristine micro-suite sources are byte-identical
  after the matrix (isolation invariant).

**Benchmark scope (binding):** the 8 hand-authored micro-suite tasks support
**infrastructure-level and exploratory** findings only. No generalization
claim about model quality on coding benchmarks in general will be made from
this experiment. Broader claims require a suitable external benchmark and
sufficient data (separate pre-registration).

**Statistical limitations (binding):** 8 task clusters ⇒ wide
cluster-bootstrap CIs; seeds are repeated measures within tasks, not
independent clusters. All comparisons are exploratory; no confirmatory
claims; no multiple-arm testing in EXP-002 (single arm), so no
multiple-comparison correction is required — if arms are added later, that
is a deviation requiring re-registration.

## 2. Stop Rule

- Maximum episodes: **24** (8 tasks × 3 seeds: 0, 1, 2), single arm.
- Per-episode budgets: `max_steps=30`, `max_tokens=100000`,
  `max_wallclock_s=600` (frozen config below).
- Cost ceiling: **$0 paid** (local server; recorded cost uses zero rates —
  token totals are reported instead of dollars).
- Circuit breakers (operator-enforced; the runner records but does not halt):
  stop and report if infrastructure error rate exceeds 25% after ≥8 episodes,
  if any host-isolation invariant (H3) is violated, or if the model server
  becomes unavailable mid-matrix (resume via ISS-049 semantics once restored).
- No optional stopping based on observed pass rates.

## 3. Config Hash

Frozen `ExperimentConfig` (hash computed with `git_commit=""`; the runner
stamps the execution-time HEAD and the executed hash is recorded in §4 when
run — a difference limited to that stamp must be reported as such):

- **Experiment Config Hash:** `4d61e09824e98ebfc05d80328cfb917e8e6aa64ce5276bf5a579fe20aa449ac3`
- **Git Commit SHA (pre-registration):** recorded by the merging PR for ISS-050
- **Active Task Split / Manifest ID:** `micro-suite-v1` (8 tasks, no held-out
  split for this exploratory baseline; split consumption is a later experiment)
- **Key Parameters:** `model_name=Qwen/Qwen2.5-Coder-7B-Instruct`,
  `temperature=0.0`, `seed=0` (per-episode seeds 0/1/2 via matrix),
  `context_policy=full_history`, `edit_format=search_replace`,
  `tools_enabled=[view, search, edit, run, submit, patch, outline]`,
  `hooks_enabled=[]`, sandbox limits at schema defaults
  (256 MiB, 50k µs CPU quota, 64 PIDs, network disabled).

## 4. Result

**NOT EXECUTED.** Prerequisites audit at pre-registration time
(2026-12-14, development machine):

- GPU present: NVIDIA RTX 3060, **6144 MiB** — below the ~15 GB FP16
  footprint for the 7B model (ADR-0002); an AWQ/GPTQ variant (~5 GB) is
  untested and would itself be a configuration deviation.
- Model server: **not running** (`127.0.0.1:8000` unreachable); `vllm` is
  not installed in the development environment; `scripts/serve.sh` targets
  a Linux shell environment.
- Docker daemon: **unavailable** (ISS-047 remains open), so sandboxed
  execution cannot yet be daemon-verified; a host opt-in run would weaken
  the H3 isolation claim and must not be smuggled in silently.

How the driver (`scripts/run_exp002.py`) behaves today: it refuses to start
against an unreachable server (clean error, no fabricated measurements),
and its wiring is smoke-tested against the deterministic mock server —
those smoke episodes measure plumbing, not the model, and are not reported
as EXP-002 results anywhere.

## 5. Decision

- **Proceed to execution only when:** (1) a model server answering
  `/health` with the target (or an explicitly re-registered quantized)
  model is reachable, (2) GPU memory is sufficient for the chosen weights,
  (3) sandboxed execution is daemon-verified (ISS-047) or a host opt-in is
  explicitly declared as a deviation in §4, and (4) benchmark scope above
  is re-confirmed at execution time.
- Until then EXP-002 stays pre-registered-not-executed. Any future numbers
  must come from the runner's persisted rows under the executed config hash.
