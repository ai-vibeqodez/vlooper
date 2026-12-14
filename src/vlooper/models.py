"""Shared task models."""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal

TaskKind = Literal["issue", "pr"]
TriggerSource = Literal["T1", "T2", "T3", "T4"]
RunOutcome = Literal["completed", "failed", "interrupted"]


class State(StrEnum):
    NEW = "NEW"
    PREPARING = "PREPARING"
    IMPLEMENTING = "IMPLEMENTING"
    CHECKING = "CHECKING"
    FIXING = "FIXING"
    PUSHING = "PUSHING"
    PR_OPEN = "PR_OPEN"
    REVIEWING = "REVIEWING"
    FIXING_REVIEW = "FIXING_REVIEW"
    READY = "READY"
    AWAITING_MERGE = "AWAITING_MERGE"
    BLOCKED = "BLOCKED"
    DONE = "DONE"
    STOPPED = "STOPPED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    SKIPPED = "SKIPPED"


@dataclass(frozen=True, slots=True)
class Task:
    id: int
    repo: str
    kind: TaskKind
    number: int
    state: State
    branch: str | None = None
    pr_number: int | None = None
    session_id: str | None = None
    attempts: int = 0
    fix_rounds: int = 0
    review_rounds: int = 0
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class Trigger:
    source: TriggerSource
    repo: str
    kind: TaskKind
    number: int
    task_id: int
    author: str
    comment_id: int | None = None
    body: str | None = None
    review_state: str | None = None


@dataclass(slots=True)
class RunUsage:
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.reasoning_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
        )


@dataclass(frozen=True, slots=True)
class RunResult:
    session_id: str
    exit_code: int
    outcome: RunOutcome
    reason: str | None
    summary: str
    error: str | None
    usage: RunUsage
    transcript_path: Path
    stderr_tail: str
    duration_seconds: float
    steps: int
