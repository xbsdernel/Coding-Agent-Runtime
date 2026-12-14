"""Agent-loop state machine with budget enforcement (ISS-024).

Explicit finite state machine::

    awaiting_model --(tool calls)--> executing_tool --(results)--> awaiting_model
    awaiting_model --(submit)------> submitted            [terminal]
    any state      --(budget hit)--> budget_exhausted      [terminal]
    executing_tool --(stall)-------> stalled               [terminal]
    awaiting_model --(model error)-> errored               [terminal]

Guarantees:
- Each budget type (steps, tokens, wall-clock, cost) stops the episode
  with its own ``StopReason`` (see ``codeagent.schemas.StopReason``).
- Tool exceptions become observations (``tool_result`` trace events with
  ``is_error=True``); the loop continues.
- Model errors are retried at loop level (``model_retries`` additional
  attempts) before the episode ends ``errored``.
- Stall detection (ISS-025): repeated identical actions, oscillating
  edits, or mutating actions that change no files stop the episode with
  reason ``stalled``; ``BudgetSpec.stall_action="warn_then_stop"`` first
  traces a single ``stall_detected`` warning. Text-only model turns are
  recorded as a synthetic no-tool action, so consecutive prose responses
  stall instead of silently burning the step budget (ISS-032).
- No episode ends without a recorded stop reason: every terminal
  transition writes a ``state_change`` trace event carrying
  ``stop_reason``. A run killed halfway (no terminal event) is reported
  as ``unfinished`` by :func:`stop_reason_for_trace`.
- Context policies and hooks are opt-in (ISS-033): ``context_policy``
  masks the messages sent to the model each turn (traced as
  ``context_policy``), and ``hook_runner`` traces plan results, refuses
  tamper-flagged patches, and appends verification observations after a
  successful mutating tool.
- Tool parsing is opt-in (ISS-037): with ``tool_mode=None`` (default) the
  legacy native ``<tool_call>`` parser runs unchanged; with a ``ToolMode``
  set, ``tool_parser.parse_tool_call_by_mode`` validates arguments against
  the tool definitions and invalid calls become error observations
  instead of reaching the tool registry.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from codeagent.chat_template import ChatMessage, ToolDefinition, parse_tool_calls
from codeagent.context import ContextPolicy, apply_context_policy, context_tokens
from codeagent.schemas import BudgetSpec, EventKind, StopReason
from codeagent.stall import StallDetection, StallDetector
from codeagent.tool_parser import ToolMode, parse_tool_call_by_mode
from codeagent.tools import ToolExecutionResult, get_core_tool_definitions
from codeagent.trace import TraceReader, TraceWriter

if TYPE_CHECKING:
    from codeagent.hooks import HookResult, HookRunner


class LoopState(StrEnum):
    """States of the agent-loop finite state machine."""

    awaiting_model = "awaiting_model"
    executing_tool = "executing_tool"
    submitted = "submitted"
    budget_exhausted = "budget_exhausted"
    stalled = "stalled"
    errored = "errored"


TERMINAL_STATES = frozenset(
    {
        LoopState.submitted,
        LoopState.budget_exhausted,
        LoopState.stalled,
        LoopState.errored,
    }
)

_MUTATING_TOOLS = frozenset({"edit", "patch"})
_NO_TOOL_CALL_ACTION = "__no_tool_call__"


@dataclass
class ModelResponse:
    """One model turn as seen by the loop (adapter-normalised)."""

    content: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float = 0.0


class ModelAdapter(Protocol):
    """Anything the loop can ask for the next model turn."""

    async def complete(self, messages: list[ChatMessage]) -> ModelResponse: ...


class ToolExecutor(Protocol):
    """Anything the loop can execute tools on (e.g. CoreToolRegistry)."""

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> ToolExecutionResult: ...


class EpisodeResult(BaseModel):
    """Outcome of one episode; always carries a recorded stop reason."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    stop_reason: StopReason
    final_state: LoopState
    steps_used: int = Field(default=0, ge=0)
    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    cached_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    wallclock_s: float = Field(default=0.0, ge=0.0)


def stop_reason_for_trace(trace_path: Path | str) -> StopReason:
    """Report the stop reason recorded in a trace file.

    Returns the ``stop_reason`` from the last terminal ``state_change``
    event, or ``unfinished`` when the trace contains no terminal event
    (e.g. the run was killed halfway). The trace must still be parseable
    JSONL — a truncated final line raises ``ValueError`` from
    ``TraceReader`` rather than being silently swallowed.
    """
    events = TraceReader(trace_path).events()
    for event in reversed(events):
        if event.kind == EventKind.state_change:
            reason = event.payload.get("stop_reason")
            if reason:
                return StopReason(reason)
    return StopReason.unfinished


class AgentLoop:
    """Finite-state agent loop over a model adapter and a tool executor."""

    def __init__(
        self,
        *,
        budget: BudgetSpec,
        model: ModelAdapter,
        tools: ToolExecutor,
        trace_writer: TraceWriter,
        run_id: str,
        model_retries: int = 2,
        clock: Callable[[], float] = time.monotonic,
        stall_detector: StallDetector | None = None,
        context_policy: ContextPolicy | str | None = None,
        context_keep_last: int = 3,
        context_chunk_size: int = 4,
        hook_runner: HookRunner | None = None,
        workspace: Path | str | None = None,
        tool_mode: ToolMode | str | None = None,
        tool_definitions: dict[str, ToolDefinition] | None = None,
    ) -> None:
        if model_retries < 0:
            raise ValueError("model_retries must be >= 0")
        if context_keep_last < 0:
            raise ValueError("context_keep_last must be >= 0")
        if context_chunk_size < 2:
            raise ValueError("context_chunk_size must be >= 2")
        self.budget = budget
        self.model = model
        self.tools = tools
        self.trace_writer = trace_writer
        self.run_id = run_id
        self.model_retries = model_retries
        self.clock = clock
        self.stall_detector = stall_detector or StallDetector(window=budget.stall_window)
        self.context_policy = ContextPolicy(context_policy) if context_policy is not None else None
        self.context_keep_last = context_keep_last
        self.context_chunk_size = context_chunk_size
        self.hook_runner = hook_runner
        self.tool_mode = ToolMode(tool_mode) if tool_mode is not None else None
        self.tool_definitions = tool_definitions
        self.workspace = Path(workspace).resolve() if workspace is not None else None
        self.state = LoopState.awaiting_model
        self._step = 0
        self._prompt_tokens = 0
        self._completion_tokens = 0
        self._cached_tokens = 0
        self._cost_usd = 0.0
        self._started_at = 0.0

    # -- trace helpers -----------------------------------------------------

    def _log(self, kind: EventKind, payload: dict[str, Any], **kw: Any) -> None:
        self.trace_writer.log(self.run_id, self._step, kind, payload, **kw)

    def _parse_turn(self, content: str) -> list[dict[str, Any]]:
        """Parse one model turn into normalised tool-call dicts.

        Each entry carries ``name``, ``arguments``, ``valid`` and
        ``parse_error``. With no ``tool_mode`` the legacy native parser is
        used and every call is treated as valid (historical behaviour).
        """
        if self.tool_mode is None:
            return [
                {
                    "name": str(c.get("name", "")),
                    "arguments": c.get("arguments") or {},
                    "valid": True,
                    "parse_error": None,
                }
                for c in parse_tool_calls(content)
            ]
        definitions = self.tool_definitions or get_core_tool_definitions()
        calls: list[dict[str, Any]] = []
        for parsed in parse_tool_call_by_mode(content, self.tool_mode, definitions):
            calls.append(
                {
                    "name": parsed.name,
                    "arguments": parsed.arguments if isinstance(parsed.arguments, dict) else {},
                    "valid": parsed.is_valid,
                    "parse_error": None
                    if parsed.is_valid
                    else (parsed.error or "invalid tool call"),
                }
            )
        return calls

    def _messages_for_model(self, history: list[ChatMessage]) -> list[ChatMessage]:
        """Apply the configured context policy and trace its effect.

        Stored history is never mutated; masking builds a fresh message
        list for this model call only.
        """
        if self.context_policy is None:
            return history
        masked = apply_context_policy(
            history,
            self.context_policy,
            keep_last=self.context_keep_last,
            chunk_size=self.context_chunk_size,
        )
        full_tokens = context_tokens(history)
        prompt_tokens = context_tokens(masked)
        self._log(
            EventKind.context_policy,
            {
                "policy": self.context_policy.value,
                "messages": len(masked),
                "masked_messages": sum(
                    1
                    for before, after in zip(history, masked, strict=True)
                    if before.content != after.content
                ),
                "full_tokens": full_tokens,
                "prompt_tokens": prompt_tokens,
            },
        )
        return masked

    def _log_hook_result(self, result: HookResult) -> None:
        """Trace one hook result; drop bulky payloads (e.g. safe_patch)."""
        kind = EventKind.plan if result.hook == "plan" else EventKind.hook_result
        metadata = {k: v for k, v in result.metadata.items() if k != "safe_patch"}
        self._log(
            kind,
            {
                "hook": result.hook,
                "triggered": result.triggered,
                "output": result.output,
                "is_error": result.is_error,
                "token_cost": result.token_cost,
                "metadata": metadata,
            },
        )

    def _workspace_path(self) -> Path | None:
        """Workspace for verification hooks: explicit path or tool registry root."""
        if self.workspace is not None:
            return self.workspace
        repo_dir = getattr(self.tools, "repo_dir", None)
        return Path(repo_dir).resolve() if repo_dir is not None else None

    def _transition(self, to_state: LoopState, stop_reason: StopReason | None = None) -> None:
        payload: dict[str, Any] = {"from_state": self.state.value, "to_state": to_state.value}
        if stop_reason is not None:
            payload["stop_reason"] = stop_reason.value
        self.state = to_state
        self._log(EventKind.state_change, payload)

    def _finish(self, to_state: LoopState, reason: StopReason) -> EpisodeResult:
        self._transition(to_state, stop_reason=reason)
        return EpisodeResult(
            run_id=self.run_id,
            stop_reason=reason,
            final_state=self.state,
            steps_used=self._step,
            prompt_tokens=self._prompt_tokens,
            completion_tokens=self._completion_tokens,
            cached_tokens=self._cached_tokens,
            cost_usd=self._cost_usd,
            wallclock_s=max(0.0, self.clock() - self._started_at),
        )

    # -- budget checks -----------------------------------------------------

    def _budget_stop(self) -> StopReason | None:
        """Return the budget stop reason if any budget is now exhausted."""
        if self.clock() - self._started_at >= self.budget.max_wallclock_s:
            return StopReason.budget_wallclock
        if self._prompt_tokens + self._completion_tokens >= self.budget.max_tokens:
            return StopReason.budget_tokens
        if self._cost_usd >= self.budget.max_cost_usd:
            return StopReason.budget_cost
        return None

    # -- model interaction -------------------------------------------------

    async def _ask_model(self, messages: list[ChatMessage]) -> ModelResponse | None:
        """Call the model with loop-level retries; None means give up (errored)."""
        last_error: Exception | None = None
        for attempt in range(self.model_retries + 1):
            self._log(EventKind.model_request, {"attempt": attempt})
            try:
                response = await self.model.complete(messages)
            except Exception as exc:  # model errors trigger adapter retries
                last_error = exc
                self._log(
                    EventKind.error,
                    {"error": str(exc), "attempt": attempt, "exception": type(exc).__name__},
                )
                continue
            self._log(
                EventKind.model_response,
                {"attempt": attempt},
                prompt_tokens=response.prompt_tokens,
                completion_tokens=response.completion_tokens,
                cached_tokens=max(0, min(response.cached_tokens, response.prompt_tokens)),
            )
            return response
        _ = last_error
        return None

    # -- main loop ---------------------------------------------------------

    def _stop_for_stall(self, detection: StallDetection) -> EpisodeResult:
        """Trace the one-time warning (if configured) and end ``stalled``."""
        if self.budget.stall_action == "warn_then_stop" and detection.should_warn:
            self._log(
                EventKind.error,
                {
                    "warning": "stall_detected",
                    "stall_kind": detection.kind.value,
                    "detail": detection.detail,
                },
            )
        return self._finish(LoopState.stalled, StopReason.stalled)

    def _maybe_verify(
        self,
        tool_name: str,
        result: ToolExecutionResult,
        history: list[ChatMessage],
    ) -> None:
        """Run the verify hook after a successful mutating tool, if configured."""
        if self.hook_runner is None or tool_name not in _MUTATING_TOOLS or result.is_error:
            return
        workspace = self._workspace_path()
        if workspace is None:
            return
        verification = self.hook_runner.run_verification(workspace)
        if verification is None:
            return
        self._log_hook_result(verification)
        history.append(
            ChatMessage(
                role="tool",
                name="verify",
                content=verification.output,
                tool_call_id=f"verify-{self._step}-{tool_name}",
            )
        )

    async def run(self, messages: list[ChatMessage]) -> EpisodeResult:
        """Run one episode to a terminal state with a recorded stop reason."""
        self._started_at = self.clock()
        history = list(messages)
        while self.state not in TERMINAL_STATES:
            # Pre-turn budget gates: wall-clock/tokens/cost via
            # _budget_stop, steps explicitly here.
            reason = self._budget_stop()
            if reason is not None:
                return self._finish(LoopState.budget_exhausted, reason)
            if self._step >= self.budget.max_steps:
                return self._finish(LoopState.budget_exhausted, StopReason.budget_steps)

            response = await self._ask_model(self._messages_for_model(history))
            if response is None:
                return self._finish(LoopState.errored, StopReason.errored)
            self._step += 1
            self._prompt_tokens += response.prompt_tokens
            self._completion_tokens += response.completion_tokens
            self._cached_tokens += max(0, min(response.cached_tokens, response.prompt_tokens))
            self._cost_usd += response.cost_usd

            reason = self._budget_stop()
            if reason is not None:
                return self._finish(LoopState.budget_exhausted, reason)

            tool_calls = self._parse_turn(response.content)
            history.append(
                ChatMessage(
                    role="assistant",
                    content=response.content,
                    tool_calls=[
                        {"name": c["name"], "arguments": c["arguments"]} for c in tool_calls
                    ]
                    or None,
                )
            )
            if self.hook_runner is not None:
                for hook_result in self.hook_runner.on_model_output(response.content, self._step):
                    self._log_hook_result(hook_result)
            if not tool_calls:
                # Text-only turns are unproductive actions too: record a
                # canonical no-tool action so repeated prose trips the
                # stall rule instead of consuming the whole step budget.
                detection = self.stall_detector.observe(_NO_TOOL_CALL_ACTION, {})
                if detection is not None:
                    return self._stop_for_stall(detection)
                continue

            self._transition(LoopState.executing_tool)
            submitted = False
            for call in tool_calls:
                name = str(call.get("name", ""))
                arguments = call.get("arguments") or {}
                if not isinstance(arguments, dict):
                    arguments = {"value": arguments}
                self._log(
                    EventKind.tool_call,
                    {
                        "tool": name,
                        "arguments": arguments,
                        "valid": bool(call.get("valid", True)),
                        "parse_error": call.get("parse_error"),
                    },
                )
                if not call.get("valid", True):
                    # Schema/parse-invalid calls never reach the registry;
                    # the model gets a deterministic error observation.
                    result = ToolExecutionResult(
                        output=f"Error: invalid tool call '{name}': {call.get('parse_error')}",
                        is_error=True,
                    )
                    self._log(
                        EventKind.tool_result,
                        {"tool": name, "is_error": True, "output": result.output},
                    )
                    history.append(
                        ChatMessage(
                            role="tool",
                            name=name,
                            content=result.output,
                            tool_call_id=f"step-{self._step}-{name}",
                        )
                    )
                    changed_inv: bool | None = None
                    if name in _MUTATING_TOOLS:
                        changed_inv = False
                    detection = self.stall_detector.observe(name, arguments, changed=changed_inv)
                    if detection is not None:
                        return self._stop_for_stall(detection)
                    continue
                tamper_output: str | None = None
                if name == "patch" and self.hook_runner is not None:
                    patch_text = arguments.get("patch")
                    if isinstance(patch_text, str):
                        tamper = self.hook_runner.on_patch(patch_text)
                        if tamper is not None:
                            self._log_hook_result(tamper)
                            if tamper.triggered and tamper.is_error:
                                tamper_output = tamper.output
                if tamper_output is not None:
                    # Fail closed: a tampered patch never reaches the registry.
                    result = ToolExecutionResult(output=f"Error: {tamper_output}", is_error=True)
                else:
                    try:
                        result = self.tools.execute(name, arguments)
                    except Exception as exc:  # tool exceptions become observations
                        result = ToolExecutionResult(
                            output=f"Error: tool '{name}' raised {type(exc).__name__}: {exc}",
                            is_error=True,
                        )
                self._log(
                    EventKind.tool_result,
                    {"tool": name, "is_error": result.is_error, "output": result.output},
                )
                history.append(
                    ChatMessage(
                        role="tool",
                        name=name,
                        content=result.output,
                        tool_call_id=f"step-{self._step}-{name}",
                    )
                )
                if name == "submit" and not result.is_error:
                    submitted = True
                # Stall detection (ISS-025): mutating tools report whether
                # they changed a file; other tools pass changed=None.
                changed: bool | None = None
                if name in _MUTATING_TOOLS:
                    changed = not result.is_error
                detection = self.stall_detector.observe(name, arguments, changed=changed)
                if detection is not None:
                    return self._stop_for_stall(detection)
                self._maybe_verify(name, result, history)
            if submitted:
                return self._finish(LoopState.submitted, StopReason.submitted)
            self._transition(LoopState.awaiting_model)
        # Unreachable: terminal states are only entered via _finish(),
        # which returns immediately. Guarded so a future refactor cannot
        # silently exit the loop without a recorded stop reason.
        raise AssertionError("agent loop exited without a stop reason")
