# Loop Hooks (ISS-029)

`codeagent.hooks` provides three hooks that an episode driver can call at
defined points. Every hook returns a `HookResult` (a Pydantic model with
`hook`, `triggered`, `output`, `is_error`, `token_cost`, `metadata`); hooks
never raise for expected conditions and never decide the stop reason.

| Hook | Called on | Effect |
|------|-----------|--------|
| `PlanHook` | model output | Records the first `<plan>…</plan>` of the run. |
| `VerifyHook` | after an edit | Runs a command in the workspace; returns PASS/FAIL and its token cost. |
| `TamperHook` | candidate patch | Flags patches that modify grader-owned test files. |

## Plan hook

```python
plan = PlanHook()
result = plan.observe(model_text, step=0)  # None if absent or already recorded
if result is not None:
    transcript.append(result.output)
```

Only the first non-empty plan is recorded; later plans are ignored
(`observe` returns `None`), so the recorded plan stays stable for the run.

## Verify hook

```python
verify = VerifyHook(["python", "-m", "pytest", "-q"], timeout_s=60)
result = verify.run(workspace)
# result.output starts with "verification PASS:" or "verification FAIL:"
# result.token_cost is the number of ChatML tokens the observation adds
```

The command runs through `codeagent.runner.run_with_timeout`, so it has a
hard timeout and an output cap. A failing command is a normal
`is_error=True` result, not an exception. `token_cost` matters because the
observation is appended to the conversation and is re-sent on every later
step; a verify hook is not free.

## Tamper hook

```python
tamper = TamperHook(task.test_files)
result = tamper.check(candidate_patch)
if result.is_error:
    candidate_patch = result.metadata["safe_patch"]  # test edits stripped
```

Detection and stripping reuse `patch_modifies_test_files` and
`strip_test_modifications` from the grader, so hooks and grading agree on
what counts as a grader-owned test file.

## Composition

`HookRunner` wires the hooks for one episode:

- `on_model_output(text, step)` → list of results (plan);
- `on_patch(patch)` → tamper result or `None`;
- `run_verification(workspace)` → verify result or `None`.

Optional hooks that were not configured return `None`, which lets the same
driver code run with and without verification.

## AgentLoop integration (ISS-033)

Pass the runner to the loop:

```python
loop = AgentLoop(
    budget=budget,
    model=model,
    tools=registry,
    trace_writer=writer,
    run_id="run-1",
    workspace=workspace,
    hook_runner=HookRunner(
        verify=VerifyHook(["python", "-m", "pytest", "-q"]),
        tamper=TamperHook(task.test_files),
    ),
)
```

The loop then:

- traces the first plan as a `plan` event after each model turn;
- checks every `patch` tool call with `TamperHook` **before** execution —
  a flagged patch never reaches the registry and becomes an error
  observation, so tampering fails closed;
- runs `VerifyHook` after a successful `edit`/`patch` and appends the
  PASS/FAIL observation to the transcript (traced as `hook_result`).

Without a `HookRunner` the loop behaves exactly as before.
