"""Stall detection for the agent loop (ISS-025).

Detects three unproductive patterns over the stream of executed tool
actions:

- ``repeated_action`` — the identical action (tool + arguments) repeated
  ``window`` times consecutively.
- ``oscillating_actions`` — an A,B,A,B alternation (two distinct actions
  alternating for two full cycles), e.g. edits flipping a file back and
  forth.
- ``no_file_changes`` — ``no_change_window`` consecutive mutating actions
  (``changed is False``) that produced no file change. Non-mutating
  actions pass ``changed=None`` and do not advance this counter, so
  legitimate reading/exploration steps never trigger it.

A detection is reported once with ``should_warn=True``; subsequent
detections still fire but never warn again (warn-once semantics). The
loop decides what to do with a detection based on
``BudgetSpec.stall_action`` (``warn_then_stop`` traces a warning then
stops with reason ``stalled``; ``stop_immediately`` stops silently).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from codeagent.schemas import stable_json


class StallKind(StrEnum):
    """Which unproductive pattern fired."""

    repeated_action = "repeated_action"
    oscillating_actions = "oscillating_actions"
    no_file_changes = "no_file_changes"


@dataclass(frozen=True)
class StallDetection:
    """One stall detection returned by ``StallDetector.observe``."""

    kind: StallKind
    detail: str
    should_warn: bool


class StallDetector:
    """Stateful detector fed one executed action at a time."""

    def __init__(self, window: int = 3, no_change_window: int | None = None) -> None:
        if window < 2:
            raise ValueError("window must be >= 2")
        self.window = window
        self.no_change_window = no_change_window if no_change_window is not None else window
        if self.no_change_window < 1:
            raise ValueError("no_change_window must be >= 1")
        self._fingerprints: list[str] = []
        self._no_change_streak = 0
        self._warned = False

    @property
    def warned(self) -> bool:
        return self._warned

    def _detect(self, kind: StallKind, detail: str) -> StallDetection:
        should_warn = not self._warned
        self._warned = True
        return StallDetection(kind=kind, detail=detail, should_warn=should_warn)

    def observe(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        changed: bool | None = None,
    ) -> StallDetection | None:
        """Record one executed action; return a detection if stalled."""
        fingerprint = stable_json({"tool": tool_name, "arguments": arguments or {}})
        self._fingerprints.append(fingerprint)
        hist = self._fingerprints

        # No-file-change streak (mutating actions only; None = not mutating).
        if changed is False:
            self._no_change_streak += 1
        elif changed is True:
            self._no_change_streak = 0

        if self._no_change_streak >= self.no_change_window:
            return self._detect(
                StallKind.no_file_changes,
                f"{self._no_change_streak} consecutive mutating actions changed no files",
            )

        # Repeated identical actions.
        if len(hist) >= self.window and len(set(hist[-self.window :])) == 1:
            return self._detect(
                StallKind.repeated_action,
                f"action repeated {self.window} times: {tool_name}",
            )

        # Oscillating A,B,A,B edits.
        if len(hist) >= 4:
            a, b = hist[-4], hist[-3]
            if a != b and hist[-2] == a and hist[-1] == b:
                return self._detect(
                    StallKind.oscillating_actions,
                    f"actions oscillate between two edits involving {tool_name}",
                )
        return None
