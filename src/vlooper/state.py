"""Task state machine, idempotent transitions and the single-task lease."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from enum import StrEnum

import asyncpg

from vlooper.db import kv_set, task_from_row
from vlooper.models import State, Task

log = logging.getLogger(__name__)

TASK_LEASE_LOCK_ID = 0x766C6F6F70657201
LEASE_KEY = "worker_lease"
LEASE_HEARTBEAT_SECONDS = 30.0

ACTIVE_STATES = (
    State.PREPARING,
    State.IMPLEMENTING,
    State.CHECKING,
    State.FIXING,
    State.PUSHING,
    State.PR_OPEN,
    State.REVIEWING,
    State.FIXING_REVIEW,
    State.READY,
    State.AWAITING_MERGE,
)

# Tasks waiting for the owner's merge survive a restart; merge polling finishes them.
MERGE_WAIT_STATES = (State.READY, State.AWAITING_MERGE)
RECOVERABLE_STATES = tuple(state for state in ACTIVE_STATES if state not in MERGE_WAIT_STATES)
# Blocked tasks keep their workspace and logs until the owner answers.
PROTECTED_STATES = (*ACTIVE_STATES, State.BLOCKED)


class StopReason(StrEnum):
    CRASH = "crash"
    CANCELLED = "cancelled"
    AGENT_FAILED = "agent_failed"
    AGENT_ERROR = "agent_error"
    FIX_ROUNDS = "fix_rounds"
    REVIEW_ROUNDS = "review_rounds"
    NO_CHANGES = "no_changes"
    REBASE_CONFLICT = "rebase_conflict"
    PUSH_REJECTED = "push_rejected"
    GIT_ERROR = "git_error"
    GITHUB_ERROR = "github_error"
    BILLING = "billing"
    RATE_LIMIT = "rate_limit"
    UNEXPECTED = "unexpected"


class InvalidTransition(ValueError):
    """The requested edge is not part of the task lifecycle."""


class TaskNotFound(LookupError):
    pass


_ALLOWED: dict[State, frozenset[State]] = {
    State.NEW: frozenset({State.PREPARING, State.SKIPPED}),
    State.PREPARING: frozenset({State.IMPLEMENTING, State.BLOCKED, State.STOPPED, State.FAILED}),
    State.IMPLEMENTING: frozenset({State.CHECKING, State.BLOCKED, State.STOPPED, State.FAILED}),
    State.CHECKING: frozenset({State.FIXING, State.PUSHING, State.STOPPED, State.FAILED}),
    State.FIXING: frozenset({State.CHECKING, State.STOPPED, State.FAILED}),
    State.PUSHING: frozenset({State.PR_OPEN, State.STOPPED, State.FAILED}),
    State.PR_OPEN: frozenset({State.REVIEWING, State.STOPPED, State.FAILED}),
    State.REVIEWING: frozenset({State.READY, State.FIXING_REVIEW, State.STOPPED, State.FAILED}),
    State.FIXING_REVIEW: frozenset({State.CHECKING, State.STOPPED, State.FAILED}),
    State.READY: frozenset(
        {State.AWAITING_MERGE, State.FIXING_REVIEW, State.STOPPED, State.FAILED}
    ),
    State.AWAITING_MERGE: frozenset({State.DONE, State.FIXING_REVIEW, State.STOPPED, State.FAILED}),
    State.BLOCKED: frozenset({State.PREPARING, State.IMPLEMENTING}),
}

_RETRYABLE_STATES = frozenset({State.STOPPED, State.FAILED, State.CANCELLED})

_STOP_STATES = frozenset(
    {
        State.STOPPED,
        State.FAILED,
        State.BLOCKED,
        State.CANCELLED,
        State.SKIPPED,
    }
)


async def transition(
    pool: asyncpg.Pool,
    task_id: int,
    target: State,
    *,
    reason: str | None = None,
    pr_number: int | None = None,
    increment_fix_rounds: bool = False,
    increment_review_rounds: bool = False,
) -> Task:
    """Move a task to a new state in one row-locked transaction.

    Replaying the same transition is a no-op, so a crash between persistence and the
    following side effect can be retried safely.
    """
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT * FROM tasks WHERE id = $1 FOR UPDATE", task_id)
        if row is None:
            raise TaskNotFound(f"task {task_id} not found")
        current = State(row["state"])
        if current == target:
            return task_from_row(row)
        if target not in _ALLOWED.get(current, frozenset()):
            raise InvalidTransition(f"{current.value} -> {target.value} is not allowed")
        updated = await conn.fetchrow(
            """
            UPDATE tasks
            SET state = $2,
                last_error = $3,
                pr_number = COALESCE($4, pr_number),
                fix_rounds = fix_rounds + $5,
                review_rounds = review_rounds + $6,
                updated_at = now()
            WHERE id = $1
            RETURNING *
            """,
            task_id,
            target.value,
            reason if target in _STOP_STATES else None,
            pr_number,
            1 if increment_fix_rounds else 0,
            1 if increment_review_rounds else 0,
        )
        assert updated is not None
        return task_from_row(updated)


async def requeue(pool: asyncpg.Pool, task_id: int) -> Task:
    """Explicit owner retry: only stopped/failed/cancelled tasks go back to NEW."""
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT * FROM tasks WHERE id = $1 FOR UPDATE", task_id)
        if row is None:
            raise TaskNotFound(f"task {task_id} not found")
        current = State(row["state"])
        if current not in _RETRYABLE_STATES:
            raise InvalidTransition(f"{current.value} -> NEW")
        updated = await conn.fetchrow(
            """
            UPDATE tasks
            SET state = 'NEW', last_error = NULL, fix_rounds = 0, review_rounds = 0,
                updated_at = now()
            WHERE id = $1
            RETURNING *
            """,
            task_id,
        )
        assert updated is not None
        return task_from_row(updated)


async def _write_heartbeat(pool: asyncpg.Pool, task_id: int) -> None:
    await kv_set(
        pool,
        LEASE_KEY,
        {"task_id": task_id, "heartbeat_at": datetime.now(UTC).isoformat()},
    )


async def _heartbeat_loop(pool: asyncpg.Pool, task_id: int, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await _write_heartbeat(pool, task_id)
        except Exception:
            log.exception("lease heartbeat failed", extra={"task_id": task_id})


@asynccontextmanager
async def task_lease(
    pool: asyncpg.Pool,
    task_id: int,
    *,
    heartbeat_seconds: float = LEASE_HEARTBEAT_SECONDS,
) -> AsyncIterator[bool]:
    """Hold the single global task lock while a task is being worked on."""
    if heartbeat_seconds <= 0:
        raise ValueError("heartbeat_seconds must be positive")
    conn = await pool.acquire()
    try:
        locked = bool(await conn.fetchval("SELECT pg_try_advisory_lock($1)", TASK_LEASE_LOCK_ID))
        if not locked:
            yield False
            return
        heartbeat: asyncio.Task[None] | None = None
        try:
            await _write_heartbeat(pool, task_id)
            heartbeat = asyncio.create_task(_heartbeat_loop(pool, task_id, heartbeat_seconds))
            yield True
        finally:
            if heartbeat is not None:
                heartbeat.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat
            with contextlib.suppress(Exception):
                await pool.execute("DELETE FROM kv WHERE key = $1", LEASE_KEY)
            with contextlib.suppress(Exception):
                await conn.execute("SELECT pg_advisory_unlock($1)", TASK_LEASE_LOCK_ID)
    finally:
        await pool.release(conn)
