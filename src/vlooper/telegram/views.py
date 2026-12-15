"""Text views for Telegram: task status, queue, cost, logs and the digest."""

import shutil
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import asyncpg

from vlooper.agent.transcript import last_activity, tail_lines
from vlooper.config import Settings
from vlooper.logging import redact
from vlooper.models import State, Task
from vlooper.state import ACTIVE_STATES
from vlooper.telegram.control import Control

_QUEUE_STATES = (State.NEW, *ACTIVE_STATES)


def _elapsed(delta: timedelta) -> str:
    minutes = max(int(delta.total_seconds() // 60), 0)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _one_line(text: str, limit: int = 500) -> str:
    clean = " ".join(text.split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def _pr_url(settings: Settings, task: Task) -> str | None:
    if task.pr_number is None:
        return None
    return f"https://github.com/{settings.org}/{task.repo}/pull/{task.pr_number}"


def _task_line(row: Any) -> str:
    return f"#{row['id']} {row['repo']} {row['kind']} #{row['number']} — {row['state']}"


def _run_path(settings: Settings, task_id: int, run: Any) -> Path | None:
    if run["log_path"]:
        return Path(run["log_path"])
    if run["outcome"] is None:
        return settings.data_dir / "logs" / str(task_id) / f"{run['id']}.ndjson.zst"
    return None


async def status_text(
    pool: asyncpg.Pool,
    task: Task,
    settings: Settings,
    *,
    note: str | None = None,
) -> str:
    row = await pool.fetchrow("SELECT created_at FROM tasks WHERE id = $1", task.id)
    runs = await pool.fetch(
        """
        SELECT id, role, outcome, reason, cost_usd, log_path
        FROM runs WHERE task_id = $1 ORDER BY id DESC
        """,
        task.id,
    )
    lines = [
        f"Task #{task.id} — {task.repo} {task.kind} #{task.number}",
        f"State: {task.state.value}",
    ]
    if task.last_error:
        lines.append(f"Reason: {task.last_error}")
    if row is not None:
        elapsed = datetime.now(UTC) - row["created_at"]
        lines.append(f"Elapsed: {_elapsed(elapsed)}")
    total = Decimal("0")
    for run in runs:
        total += run["cost_usd"]
    if runs:
        latest = runs[0]
        outcome = latest["outcome"] or "running"
        reason = f" ({latest['reason']})" if latest["reason"] else ""
        lines.append(f"Last run: {latest['role']} — {outcome}{reason}")
        path = _run_path(settings, task.id, latest)
        activity = last_activity(path) if path is not None else None
        if activity is not None and activity.tool:
            lines.append(f"Last tool: {activity.tool}")
        summary = activity.text if activity is not None else None
        if latest["role"] == "review":
            for run in runs[1:]:
                if run["role"] == "review":
                    continue
                path = _run_path(settings, task.id, run)
                summary = last_activity(path).text if path is not None else None
                break
        if summary:
            lines.append(f"Summary: {_one_line(summary)}")
    lines.append(f"Cost: ${total:.4f}")
    url = _pr_url(settings, task)
    if url:
        lines.append(f"PR: {url}")
    if note:
        lines.append(f"Note: {note}")
    return redact("\n".join(lines))


async def queue_text(pool: asyncpg.Pool, control: Control) -> str:
    rows = await pool.fetch(
        """
        SELECT id, repo, kind, number, state FROM tasks
        WHERE state = ANY($1::text[]) ORDER BY id
        """,
        [state.value for state in _QUEUE_STATES],
    )
    lines = []
    if control.paused:
        lines.append("Intake is paused.")
    if control.blocked_reason:
        lines.append(f"Intake is blocked: {control.blocked_reason}.")
    if not rows:
        lines.append("Queue is empty.")
        return "\n".join(lines)
    for row in rows:
        marker = " (current)" if row["id"] == control.current_task_id else ""
        lines.append(_task_line(row) + marker)
    return redact("\n".join(lines))


async def _spend(pool: asyncpg.Pool, since: datetime) -> Decimal:
    value = await pool.fetchval(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM runs WHERE started_at >= $1", since
    )
    return Decimal(value)


async def cost_text(pool: asyncpg.Pool, settings: Settings, control: Control) -> str:
    now = datetime.now(ZoneInfo(settings.tz))
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    lines = [
        f"Today: ${await _spend(pool, day):.4f}",
        f"This month: ${await _spend(pool, month):.4f}",
    ]
    current = control.current_task_id
    if current is None:
        lines.append("Current task: none")
    else:
        value = await pool.fetchval(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM runs WHERE task_id = $1", current
        )
        lines.append(f"Current task: #{current} — ${Decimal(value):.4f}")
    return "\n".join(lines)


def _disk(settings: Settings) -> str:
    path = settings.data_dir
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        usage = shutil.disk_usage("/")
    free = usage.free / (1024**3)
    total = usage.total / (1024**3)
    return f"{free:.1f} GiB free of {total:.1f} GiB"


async def digest_text(pool: asyncpg.Pool, settings: Settings) -> str:
    now = datetime.now(ZoneInfo(settings.tz))
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = await pool.fetch(
        """
        SELECT id, repo, kind, number, state, pr_number FROM tasks
        WHERE state = ANY($1::text[]) ORDER BY id
        """,
        [State.NEW.value, State.READY.value, State.AWAITING_MERGE.value],
    )
    queued = [row for row in rows if row["state"] == State.NEW.value]
    waiting = [row for row in rows if row["state"] != State.NEW.value]
    blocked = await pool.fetchval(
        "SELECT count(*) FROM tasks WHERE state = $1", State.BLOCKED.value
    )
    finished = await pool.fetch(
        """
        SELECT state, count(*) AS total FROM tasks
        WHERE updated_at >= $1 AND state = ANY($2::text[])
        GROUP BY state ORDER BY state
        """,
        day,
        [State.DONE.value, State.STOPPED.value, State.FAILED.value],
    )
    lines = ["vLooper digest"]
    lines.append(f"Queue: {len(queued)}")
    lines.extend(_task_line(row) for row in queued)
    lines.append(f"blocked: {blocked}")
    lines.append(f"Ready to merge: {len(waiting)}")
    for row in waiting:
        link = f" — https://github.com/{settings.org}/{row['repo']}/pull/{row['pr_number']}"
        lines.append(_task_line(row) + (link if row["pr_number"] else ""))
    if finished:
        lines.append("Today: " + ", ".join(f"{row['state']} {row['total']}" for row in finished))
    else:
        lines.append("Today: no finished tasks")
    month = day.replace(day=1)
    lines.append(
        f"Spend: today ${await _spend(pool, day):.4f}, month ${await _spend(pool, month):.4f}"
    )
    lines.append(f"Disk: {_disk(settings)}")
    return redact("\n".join(lines))


async def log_tail(pool: asyncpg.Pool, settings: Settings, task_id: int, count: int) -> list[str]:
    run = await pool.fetchrow(
        "SELECT id, log_path FROM runs WHERE task_id = $1 ORDER BY id DESC LIMIT 1", task_id
    )
    if run is None:
        return []
    path = (
        Path(run["log_path"])
        if run["log_path"]
        else settings.data_dir / "logs" / str(task_id) / f"{run['id']}.ndjson.zst"
    )
    return tail_lines(path, count)


async def latest_task_id(pool: asyncpg.Pool) -> int | None:
    value = await pool.fetchval("SELECT id FROM tasks ORDER BY id DESC LIMIT 1")
    return None if value is None else int(value)
