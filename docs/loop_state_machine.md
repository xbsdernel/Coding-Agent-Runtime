# Agent-Loop State Machine (ISS-024)

The agent loop (`codeagent.agent_loop.AgentLoop`) is an explicit finite
state machine over a model adapter and a tool executor. Every episode
ends with a recorded stop reason.

## Diagram

```mermaid
stateDiagram-v2
    [*] --> awaiting_model
    awaiting_model --> executing_tool: model returns tool calls
    executing_tool --> awaiting_model: tool results appended
    executing_tool --> submitted: submit tool succeeds
    awaiting_model --> budget_exhausted: step / wall-clock budget hit
    executing_tool --> budget_exhausted: token / cost / wall-clock budget hit
    awaiting_model --> errored: model retries exhausted
    executing_tool --> stalled: stall detected (ISS-025)
    submitted --> [*]
    stalled --> [*]
    budget_exhausted --> [*]
    errored --> [*]
```

## States (`LoopState`)

| State | Terminal | Meaning |
|-------|----------|---------|
| `awaiting_model` | no | Waiting for the next model turn. |
| `executing_tool` | no | Executing the tool calls from the last model turn. |
| `submitted` | yes | The `submit` tool succeeded. Stop reason: `submitted`. |
| `budget_exhausted` | yes | A budget ran out. Stop reason identifies which budget. |
| `stalled` | yes | Unproductive pattern detected. Stop reason: `stalled`. |
| `errored` | yes | Model adapter failed after all retries. Stop reason: `errored`. |

## Transitions and trace events

Every transition writes a `state_change` `TraceEvent` with payload
`{"from_state": …, "to_state": …}`; terminal transitions also carry
`"stop_reason"`. Model turns write `model_request`/`model_response`
(with token counts), tool executions write `tool_call`/`tool_result`.
Opt-in context policies write `context_policy`; plan/verify/tamper hook
results write `plan`/`hook_result` (ISS-033).

## Context policies in the loop

`AgentLoop(context_policy=..., context_keep_last=..., context_chunk_size=...)`
applies `codeagent.context.apply_context_policy` to the history before
every model call. The loop's stored history stays append-only; only the
messages handed to the adapter are masked. Each call logs a
`context_policy` event with the policy name, masked-message count and
`full_tokens`/`prompt_tokens`. `context_policy=None` (the default) sends
history unchanged.

## Hooks in the loop

`AgentLoop(hook_runner=HookRunner(...))` enables three integration points:

- after each model turn, plan results are traced as `plan` events;
- a `patch` tool call is checked by `TamperHook` before execution; a
  flagged patch is **not** executed and its error observation is fed back;
- after a successful `edit`/`patch`, `VerifyHook` runs in `workspace`
  (or the tool registry's `repo_dir`) and its PASS/FAIL observation is
  appended to the transcript and traced as `hook_result`.

`HookRunner` is optional and the loop behaves exactly as before when it
is absent.

## Tool parsing modes (ISS-037)

`AgentLoop(tool_mode=..., tool_definitions=...)` selects how model turns
become tool calls:

- `None` (default): legacy native `<tool_call>` parsing, no schema gate —
  behaviour is unchanged.
- `ToolMode.NATIVE` / `TEXT_FORMAT` / `GUIDED_DECODING`: parsed via
  `tool_parser.parse_tool_call_by_mode` and validated against the supplied
  definitions (default: `get_core_tool_definitions()`).

A call that fails parsing or schema validation never reaches the tool
registry. It is traced as `tool_call` with `valid: false` and a
`parse_error`, fed back as a deterministic error observation, and counted
for stall detection, so the model can recover.

- **Tool exceptions become observations**: a raising tool is converted to
  an error `ToolExecutionResult`, traced as `tool_result` with
  `is_error=True`, appended as a `tool` message, and the loop continues.
- **Model errors trigger adapter retries**: the loop retries the model
  call `model_retries` additional times (logging an `error` event per
  attempt) before ending `errored`.

## Budgets (`BudgetSpec`)

Checked before each model turn and again after each model response.
Usage `>=` budget exhausts it. Each budget has its own stop reason:

| Budget | Field | Stop reason |
|--------|-------|-------------|
| Steps | `max_steps` | `budget_steps` |
| Tokens (prompt + completion, cumulative) | `max_tokens` | `budget_tokens` |
| Wall-clock seconds | `max_wallclock_s` | `budget_wallclock` |
| Cost (cumulative adapter-reported USD) | `max_cost_usd` | `budget_cost` |

## Stall detection (ISS-025)

`codeagent.stall.StallDetector` watches executed actions and fires on:
repeated identical actions (`stall_window` times), oscillating
A,B,A,B edits, or `stall_window` consecutive mutating actions that
change no files. Text-only model turns are recorded as a synthetic
no-tool action with a fixed fingerprint, so consecutive prose responses
(even with different wording) stall instead of consuming the whole step
budget. With `BudgetSpec.stall_action="warn_then_stop"` (the
default) the loop traces one `stall_detected` warning event — exactly
once — immediately before the terminal `stalled` stop event; with
`"stop_immediately"` it stops without the warning.

## Unfinished episodes

If a process is killed halfway, the trace is parseable JSONL (each event
is flushed on write) but contains no terminal `state_change`.
`codeagent.agent_loop.stop_reason_for_trace(path)` then reports
`StopReason.unfinished`; otherwise it returns the recorded stop reason.
