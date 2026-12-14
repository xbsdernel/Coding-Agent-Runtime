# Statistical Evaluation Primitives (ISS-030)

`codeagent.stats` implements the estimators used in experiment reports.
Everything is pure Python (no NumPy/SciPy), seeded, and deterministic so
CI can check parity with hand-computed values.

## Cache-aware cost model (ISS-038)

`codeagent.cost.CostRates` prices an episode by splitting prompt tokens
into cached and uncached portions:

```
cost = uncached/1000 * input_per_1k
     + cached/1000   * cached_input_per_1k
     + completion/1000 * output_per_1k
```

`cached_input_per_1k` defaults to `input_per_1k`, so the historical flat
pricing is reproduced when no cache rate is configured. Cached tokens are
clamped to `[0, prompt_tokens]`. `HttpModelAdapter` extracts them from
OpenAI (`prompt_tokens_details.cached_tokens`) and DeepSeek
(`prompt_cache_hit_tokens`) usage payloads, `AgentLoop` accumulates them
into `EpisodeResult.cached_tokens` and the `model_response` trace event,
and `codeagent run --cost-per-1k-cached` sets the cached rate.

## Columnar result store (ISS-039)

`codeagent.store.ResultStore` persists `ResultRow` episode records in
DuckDB (the `eval` extra; also in `dev` for tests) so multi-arm
experiments can query pass counts and token/cost totals in SQL instead of
re-parsing traces:

```python
from codeagent import ResultStore

with ResultStore("reports/results.duckdb") as store:
    store.append(rows)  # transactional, insertion order kept
    store.query("SELECT arm, COUNT(*) n FROM result_rows GROUP BY arm")
    store.export_parquet("reports/results.parquet")
```

`store.rows()` returns validated `ResultRow` objects in insertion order,
and a missing `duckdb` raises a `ResultStoreError` naming the extra to
install.

## Multi-episode runner (ISS-049)

`ExperimentRunner` executes a task × seed × arm matrix through
`AgentLoop` with reproducible records:

- **Identity:** episode key `(task_id, arm, seed, config_hash, manifest_id)`;
  duplicate keys abort before execution.
- **Resume:** terminal rows (`pass`/`fail`) are skipped; `error` rows are
  retried and the new row supersedes by recency (the store is append-only —
  aggregate over the latest row per key). Re-running a completed matrix
  executes zero episodes.
- **Isolation:** every episode gets a fresh copy of its pristine task
  workspace; the source is never mutated. Executors are per-episode
  (sandboxed by default via `make_executor`) and always closed.
- **Failures:** per-episode exceptions synthesize an `error` row and never
  abort siblings; infrastructure failures (invalid matrix, manifest
  mismatch, unavailable executor) abort before the matrix starts.
- **Reconciliation:** the summary asserts
  `executed + skipped == scheduled` and `rows_persisted == executed`.

A replay-based demo lives at `scripts/run_matrix.py` (golden cassette,
2 arms × 2 seeds; a second invocation demonstrates resume).

## `pass@k`

For a task with `n` samples, `c` of which pass, the unbiased estimator is

```
pass@k = 1 - C(n - c, k) / C(n, k)
```

i.e. the probability that at least one of `k` draws without replacement
passes. `pass_at_k(clusters, k)` averages this over tasks; every task must
have at least `k` samples.

## `pass^k`

Reliability: the probability that `k` independent draws all pass.

```
pass^k = (c / n)^k
```

`pass_pow_k(clusters, k)` averages over tasks. As `k` grows, `pass@k`
rises and `pass^k` falls; both stay in `[0, 1]`.

Reference table used in the tests (three tasks, 4/2/2 samples):

| Task | Outcomes | `pass@1` | `pass@2` | `pass^1` | `pass^2` |
|------|----------|---------:|---------:|---------:|---------:|
| t1 | T T F F | 0.5 | 5/6 | 0.25 | 0.25 |
| t2 | T F | 0.5 | 1.0 | 0.5 | 0.25 |
| t3 | F F | 0.0 | 0.0 | 0.0 | 0.0 |
| mean | | 1/3 | 11/18 | 1/3 | 1/6 |

## Cluster bootstrap CI

```python
from codeagent.stats import cluster_bootstrap_ci, pass_at_k

lower, upper = cluster_bootstrap_ci(clusters, seed=0)  # pass@1
lower, upper = cluster_bootstrap_ci(clusters, lambda sample: pass_at_k(sample, 5), seed=0)
```

Whole **tasks** are resampled with replacement, then the statistic is
recomputed on each resample and the percentile interval is taken. This is
the right unit: episodes from the same task are correlated, so resampling
episodes treats them as independent evidence and produces intervals that
are too narrow. The function uses a local `random.Random(seed)`, so runs
with the same seed are reproducible and the global RNG is untouched. The
interval is widened when needed to contain the point estimate.

## Exact McNemar test

For paired arms, only discordant pairs carry information:

| | B pass | B fail |
|---|---:|---:|
| **A pass** | — | `b10` |
| **A fail** | `b01` | — |

Under the null the discordant pairs are symmetric, so
`X ~ Binomial(n, 0.5)` with `n = b01 + b10` and

```
p = 2 * P(X <= min(b01, b10))     (capped at 1)
```

`mcnemar_exact(a, b)` returns the discordant counts, `n_discordant`, and
the exact two-sided `p_value`.

| Discordant (`b01` vs `b10`) | p-value |
|---|---:|
| 0 vs 0 | 1.0 |
| 10 vs 0 | 2/1024 = 0.001953125 |
| 3 vs 1 | 10/16 = 0.625 |
| 5 vs 5 | 1.0 |

## Micro-suite reporting (ISS-035)

`scripts/grade_micro_suite.py` grades the micro-suite and summarises the
resulting `repo,patch_type,verdict` table with the primitives above:

```bash
python scripts/grade_micro_suite.py \
  --suite-dir micro_suite \
  --output reports/micro_suite_results.csv \
  --stats-output reports/micro_suite_stats.json
```

Each **repo** is a task cluster. For every patch type (`gold`, `trap`) the
summary reports `support` (repos), `samples` (graded episodes), `pass@k`,
`pass^k`, and a seeded 95% cluster-bootstrap CI (`ci_low`, `ci_high`) of
`pass@k`. Repeated rows for one repo/patch type become multiple samples in
that cluster.

The JSON is written atomically with sorted keys, `\n` line endings, six
decimal places, and no timestamps, so identical grade tables produce
byte-identical files. The bootstrap seed (`--stats-seed`, default `0`),
resample count (`--stats-n-boot`, default `2000`), and tail probability
(`--stats-alpha`, default `0.05`) are recorded in the output.

Empty or partial grade tables are explicit, not undefined: a patch type
with no rows has `support: 0` and `null` metrics, and extra patch types
appear after `gold`/`trap` in first-seen order.

