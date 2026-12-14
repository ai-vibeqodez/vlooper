"""PostgreSQL pool and SQL migrations."""

import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

import asyncpg

from vlooper.models import State, Task, TaskKind

MIGRATIONS_DIR = Path(__file__).with_name("migrations")
MIGRATION_LOCK_ID = 0x766C6F6F706572  # "vlooper" as ASCII; serialises startup migrations


async def create_pool(dsn: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(dsn, min_size=1, max_size=5)


async def migrate(pool: asyncpg.Pool) -> list[str]:
    """Apply pending migrations under an advisory lock; return the filenames applied now."""
    applied_now: list[str] = []
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", MIGRATION_LOCK_ID)
        await conn.execute(
            """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    filename TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
        )
        rows = await conn.fetch("SELECT filename FROM schema_migrations")
        applied = {row["filename"] for row in rows}
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            if path.name in applied:
                continue
            await conn.execute(path.read_text(encoding="utf-8"))
            await conn.execute("INSERT INTO schema_migrations (filename) VALUES ($1)", path.name)
            applied_now.append(path.name)
    return applied_now


def _row_to_task(row: Any) -> Task:
    return Task(
        id=row["id"],
        repo=row["repo"],
        kind=cast(TaskKind, row["kind"]),
        number=row["number"],
        state=State(row["state"]),
        branch=row["branch"],
        pr_number=row["pr_number"],
        session_id=row["session_id"],
        attempts=row["attempts"],
        fix_rounds=row["fix_rounds"],
        review_rounds=row["review_rounds"],
        last_error=row["last_error"],
    )


async def insert_task(
    pool: asyncpg.Pool,
    *,
    repo: str,
    kind: TaskKind,
    number: int,
    state: State = State.NEW,
    branch: str | None = None,
    pr_number: int | None = None,
) -> Task | None:
    """Insert a task unless its (repo, kind, number) identity already exists."""
    row = await pool.fetchrow(
        """
        INSERT INTO tasks (repo, kind, number, state, branch, pr_number)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (repo, kind, number) DO NOTHING
        RETURNING *
        """,
        repo,
        kind,
        number,
        state.value,
        branch,
        pr_number,
    )
    return _row_to_task(row) if row is not None else None


async def tasks_with_pr(pool: asyncpg.Pool) -> list[Task]:
    rows = await pool.fetch("SELECT * FROM tasks WHERE pr_number IS NOT NULL ORDER BY id")
    return [_row_to_task(row) for row in rows]


async def blocked_issue_tasks(pool: asyncpg.Pool) -> list[Task]:
    rows = await pool.fetch(
        "SELECT * FROM tasks WHERE kind = 'issue' AND state = 'BLOCKED' ORDER BY id"
    )
    return [_row_to_task(row) for row in rows]


async def seen_comment_ids(pool: asyncpg.Pool, task_id: int) -> set[int]:
    rows = await pool.fetch("SELECT comment_id FROM seen_comments WHERE task_id = $1", task_id)
    return {row["comment_id"] for row in rows}


async def mark_comments_seen(pool: asyncpg.Pool, task_id: int, comment_ids: Iterable[int]) -> None:
    rows = [(task_id, int(comment_id)) for comment_id in comment_ids]
    if rows:
        await pool.executemany(
            """
            INSERT INTO seen_comments (task_id, comment_id) VALUES ($1, $2)
            ON CONFLICT (task_id, comment_id) DO NOTHING
            """,
            rows,
        )


async def kv_get(pool: asyncpg.Pool, key: str) -> Any | None:
    value = await pool.fetchval("SELECT value FROM kv WHERE key = $1", key)
    return None if value is None else json.loads(value)


async def kv_set(pool: asyncpg.Pool, key: str, value: Any) -> None:
    await pool.execute(
        """
        INSERT INTO kv (key, value) VALUES ($1, $2::jsonb)
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
        """,
        key,
        json.dumps(value),
    )
