"""PostgreSQL pool and SQL migrations."""

import json
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

import asyncpg

from vlooper.models import RunOutcome, RunUsage, State, Task, TaskKind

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


def task_from_row(row: Any) -> Task:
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
    return task_from_row(row) if row is not None else None


async def tasks_with_pr(pool: asyncpg.Pool) -> list[Task]:
    rows = await pool.fetch("SELECT * FROM tasks WHERE pr_number IS NOT NULL ORDER BY id")
    return [task_from_row(row) for row in rows]


async def blocked_issue_tasks(pool: asyncpg.Pool) -> list[Task]:
    rows = await pool.fetch(
        "SELECT * FROM tasks WHERE kind = 'issue' AND state = 'BLOCKED' ORDER BY id"
    )
    return [task_from_row(row) for row in rows]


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


async def add_hint(pool: asyncpg.Pool, task_id: int, hint: str) -> None:
    await pool.execute(
        """
        INSERT INTO kv (key, value) VALUES ($1, jsonb_build_array($2::text))
        ON CONFLICT (key) DO UPDATE
        SET value = kv.value || EXCLUDED.value, updated_at = now()
        """,
        f"hint:{task_id}",
        hint,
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


async def kv_pop(pool: asyncpg.Pool, key: str) -> Any | None:
    value = await pool.fetchval("DELETE FROM kv WHERE key = $1 RETURNING value", key)
    return None if value is None else json.loads(value)


def _hint_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


async def archive_hints(pool: asyncpg.Pool, task_id: int, hints: Iterable[str]) -> None:
    items = [hint.strip() for hint in hints if hint.strip()]
    if not items:
        return
    await pool.execute(
        """
        INSERT INTO kv (key, value) VALUES ($1, $2::jsonb)
        ON CONFLICT (key) DO UPDATE
        SET value = kv.value || EXCLUDED.value, updated_at = now()
        """,
        f"hint_history:{task_id}",
        json.dumps(items),
    )


async def pop_hints(pool: asyncpg.Pool, task_id: int) -> list[str]:
    hints = _hint_list(await kv_pop(pool, f"hint:{task_id}"))
    await archive_hints(pool, task_id, hints)
    return hints


async def hint_history(pool: asyncpg.Pool, task_id: int) -> list[str]:
    """Owner guidance already consumed by implementer/fixer prompts for this task."""
    return _hint_list(await kv_get(pool, f"hint_history:{task_id}"))


async def get_task(pool: asyncpg.Pool, task_id: int) -> Task | None:
    row = await pool.fetchrow("SELECT * FROM tasks WHERE id = $1", task_id)
    return task_from_row(row) if row is not None else None


async def next_new_task(pool: asyncpg.Pool) -> Task | None:
    row = await pool.fetchrow("SELECT * FROM tasks WHERE state = 'NEW' ORDER BY id LIMIT 1")
    return task_from_row(row) if row is not None else None


async def tasks_in_states(pool: asyncpg.Pool, states: Iterable[State]) -> list[Task]:
    rows = await pool.fetch(
        "SELECT * FROM tasks WHERE state = ANY($1::text[]) ORDER BY id",
        [state.value for state in states],
    )
    return [task_from_row(row) for row in rows]


async def set_task_branch(pool: asyncpg.Pool, task_id: int, branch: str) -> Task:
    row = await pool.fetchrow(
        """
        UPDATE tasks SET branch = $2, updated_at = now()
        WHERE id = $1
        RETURNING *
        """,
        task_id,
        branch,
    )
    if row is None:
        raise LookupError(f"task {task_id} not found")
    return task_from_row(row)


async def set_task_pr(pool: asyncpg.Pool, task_id: int, pr_number: int) -> Task:
    row = await pool.fetchrow(
        """
        UPDATE tasks SET pr_number = $2, updated_at = now()
        WHERE id = $1
        RETURNING *
        """,
        task_id,
        pr_number,
    )
    if row is None:
        raise LookupError(f"task {task_id} not found")
    return task_from_row(row)


async def record_attempt(pool: asyncpg.Pool, task_id: int, session_id: str) -> Task:
    """Persist the session and attempt number before starting the OpenCode process."""
    row = await pool.fetchrow(
        """
        UPDATE tasks
        SET session_id = $2, attempts = attempts + 1, updated_at = now()
        WHERE id = $1
        RETURNING *
        """,
        task_id,
        session_id,
    )
    if row is None:
        raise LookupError(f"task {task_id} not found")
    return task_from_row(row)


async def start_run(
    pool: asyncpg.Pool,
    task_id: int,
    *,
    role: str,
    model: str,
    session_id: str,
    prompt_hash: str,
) -> int:
    run_id = await pool.fetchval(
        """
        INSERT INTO runs (task_id, role, model, session_id, prompt_hash)
        VALUES ($1, $2, $3, $4, $5)
        RETURNING id
        """,
        task_id,
        role,
        model,
        session_id,
        prompt_hash,
    )
    return int(run_id)


async def finish_run(
    pool: asyncpg.Pool,
    run_id: int,
    *,
    outcome: RunOutcome,
    reason: str | None,
    model: str,
    session_id: str,
    usage: RunUsage,
    log_path: str,
) -> None:
    await pool.execute(
        """
        UPDATE runs
        SET outcome = $2, reason = $3, model = $4, session_id = $5,
            cost_usd = $6, tokens_input = $7, tokens_output = $8,
            tokens_reasoning = $9, tokens_cache_read = $10, tokens_cache_write = $11,
            log_path = $12, finished_at = now()
        WHERE id = $1
        """,
        run_id,
        outcome,
        reason,
        model,
        session_id,
        Decimal(str(usage.cost_usd)),
        usage.input_tokens,
        usage.output_tokens,
        usage.reasoning_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
        log_path,
    )


async def set_run_check_output(pool: asyncpg.Pool, run_id: int, output_tail: str) -> None:
    await pool.execute("UPDATE runs SET check_output = $2 WHERE id = $1", run_id, output_tail)


async def interrupt_open_runs(pool: asyncpg.Pool, task_id: int, *, reason: str) -> None:
    await pool.execute(
        """
        UPDATE runs
        SET outcome = 'interrupted', reason = $2, finished_at = now()
        WHERE task_id = $1 AND outcome IS NULL
        """,
        task_id,
        reason,
    )
