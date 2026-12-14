# Context Policies (ISS-028)

`codeagent.context` implements three deterministic context policies over a
ChatML conversation history. The agent loop records history append-only;
a policy decides what is sent to the model.

| Policy | Behaviour | Prefix stability |
|--------|-----------|------------------|
| `full_history` | Nothing masked. | Stable (append-only). |
| `rolling_masking` | Last `keep_last` tool observations verbatim, older ones replaced with `[observation masked: step N]`. | Breaks on every new observation. |
| `chunked_masking` | Masks sealed chunks of `chunk_size` observations; the current chunk stays intact. | Stable within a chunk; changes once per chunk boundary. |

`apply_context_policy()` never mutates its input. Placeholders are
deterministic and identify the step, so re-rendering identical history
yields byte-identical prompts.

## Cache implications

vLLM PagedAttention / SGLang RadixAttention reuse KV blocks for an
unchanged prompt prefix. `chunked_masking` changes the prefix only when a
chunk is sealed, so a `chunk_size` of 4 preserves cache hits for up to
three appended steps between invalidations. `rolling_masking` maximises
context reduction but invalidates the cached prefix every step.

## Measuring

```python
from codeagent.context import ContextPolicy, context_savings

savings = context_savings(history, ContextPolicy.chunked_masking, chunk_size=4)
print(savings.policy_tokens, savings.full_tokens, savings.savings_ratio)
```

`context_tokens()` counts ChatML tokens via `tokenize_chatml`, making the
comparison independent of the model backend.

## AgentLoop integration (ISS-033)

```python
loop = AgentLoop(
    budget=budget,
    model=model,
    tools=registry,
    trace_writer=writer,
    run_id="run-1",
    context_policy=ContextPolicy.chunked_masking,
    context_keep_last=3,
    context_chunk_size=4,
)
```

The policy is applied before every model call. Stored history remains
append-only — only the messages sent to the adapter are rewritten — and
each call writes a `context_policy` trace event with the policy name,
number of masked messages, and `full_tokens`/`prompt_tokens` so a trace
viewer can show the saving per step. The default (`None`) disables
masking.
