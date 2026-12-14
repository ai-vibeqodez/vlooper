"""Loop guards for an OpenCode run.

The guard is fed OpenCode NDJSON events and periodic file-progress samples from the
caller. A trip latches: every later call returns the same reason.
"""

import hashlib
import json
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from vlooper.config import Settings


class GuardReason(StrEnum):
    WALL_CLOCK = "wall_clock"
    STEPS = "steps"
    NO_FILE_PROGRESS = "no_file_progress"
    STEPS_WITHOUT_PROGRESS = "steps_without_progress"
    REPEATED_TOOL_INPUT = "repeated_tool_input"
    TOKENS = "tokens"
    SAME_FAILURE = "same_failure"


@dataclass(frozen=True, slots=True)
class GuardLimits:
    max_minutes: float = 90.0
    max_steps: int = 60
    max_minutes_without_progress: float = 20.0
    max_steps_without_progress: int = 25
    max_repeated_tool_input: int = 3
    max_tokens: int = 3_000_000
    max_same_failure: int = 2

    @classmethod
    def from_settings(cls, settings: Settings) -> "GuardLimits":
        return cls(
            max_minutes=settings.max_minutes,
            max_steps=settings.max_steps,
            max_minutes_without_progress=settings.max_minutes_without_progress,
            max_steps_without_progress=settings.max_steps_without_progress,
            max_repeated_tool_input=settings.max_repeated_tool_input,
            max_tokens=settings.max_tokens,
            max_same_failure=settings.max_same_failure,
        )


def _clock(now: float | None) -> float:
    return time.monotonic() if now is None else now


def _int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _input_hash(input_value: Any) -> str:
    payload = json.dumps(input_value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class LoopGuard:
    """Detect loops, stalls and runaway token use. File-progress guards activate once
    the caller supplies the first progress sample."""

    def __init__(self, limits: GuardLimits | None = None, *, now: float | None = None) -> None:
        self._limits = limits or GuardLimits()
        self._started_at = _clock(now)
        self._last_progress_at = self._started_at
        self._progress_hash: str | None = None
        self._progress_seen = False
        self._steps = 0
        self._steps_without_progress = 0
        self._last_tool_hash: str | None = None
        self._repeated_tool_count = 0
        self._tokens = 0
        self._failures: Counter[str] = Counter()
        self._trip: GuardReason | None = None

    @property
    def trip(self) -> GuardReason | None:
        return self._trip

    def _stop(self, reason: GuardReason) -> GuardReason:
        if self._trip is None:
            self._trip = reason
        return self._trip

    def check(self, *, now: float | None = None) -> GuardReason | None:
        if self._trip is not None:
            return self._trip
        current = _clock(now)
        if current - self._started_at >= self._limits.max_minutes * 60:
            return self._stop(GuardReason.WALL_CLOCK)
        if (
            self._progress_seen
            and current - self._last_progress_at >= self._limits.max_minutes_without_progress * 60
        ):
            return self._stop(GuardReason.NO_FILE_PROGRESS)
        return None

    def sample_progress(self, state_hash: str, *, now: float | None = None) -> GuardReason | None:
        if self._trip is not None:
            return self._trip
        current = _clock(now)
        if not self._progress_seen or state_hash != self._progress_hash:
            self._progress_hash = state_hash
            self._last_progress_at = current
            self._steps_without_progress = 0
            self._progress_seen = True
        return self.check(now=current)

    def observe(self, event: Mapping[str, Any], *, now: float | None = None) -> GuardReason | None:
        current = _clock(now)
        trip = self.check(now=current)
        if trip is not None:
            return trip
        kind = event.get("type")
        part = event.get("part")
        if not isinstance(part, Mapping):
            part = {}
        if kind == "step_start":
            self._steps += 1
            if self._limits.max_steps > 0 and self._steps >= self._limits.max_steps:
                return self._stop(GuardReason.STEPS)
            if self._progress_seen:
                self._steps_without_progress += 1
                if self._steps_without_progress >= self._limits.max_steps_without_progress:
                    return self._stop(GuardReason.STEPS_WITHOUT_PROGRESS)
        elif kind == "tool_use":
            state = part.get("state")
            input_value = state.get("input") if isinstance(state, Mapping) else None
            digest = _input_hash(input_value)
            if digest == self._last_tool_hash:
                self._repeated_tool_count += 1
            else:
                self._last_tool_hash = digest
                self._repeated_tool_count = 1
            if self._repeated_tool_count >= self._limits.max_repeated_tool_input:
                return self._stop(GuardReason.REPEATED_TOOL_INPUT)
        elif kind == "step_finish":
            tokens = part.get("tokens")
            if isinstance(tokens, Mapping):
                cache = tokens.get("cache")
                cache = cache if isinstance(cache, Mapping) else {}
                self._tokens += (
                    _int(tokens.get("input"))
                    + _int(tokens.get("output"))
                    + _int(tokens.get("reasoning"))
                    + _int(cache.get("read"))
                    + _int(cache.get("write"))
                )
                if self._tokens >= self._limits.max_tokens:
                    return self._stop(GuardReason.TOKENS)
        return None

    def record_failure(self, command: str, output: str) -> GuardReason | None:
        if self._trip is not None:
            return self._trip
        normalized = " ".join(command.split())
        first_line = next(
            (line.strip() for line in output.splitlines() if line.strip()),
            "",
        )
        signature = f"{normalized}\n{first_line}"
        self._failures[signature] += 1
        if self._failures[signature] >= self._limits.max_same_failure:
            return self._stop(GuardReason.SAME_FAILURE)
        return None
