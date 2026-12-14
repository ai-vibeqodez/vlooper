import asyncio
import os
from urllib.parse import urlparse

import asyncpg
import pytest

from vlooper.db import migrate


def _test_dsn() -> str:
    dsn = os.environ.get("VLOOPER_TEST_DB_DSN")
    if not dsn:
        pytest.fail("VLOOPER_TEST_DB_DSN is not set; run `make db-up` first")
    if not urlparse(dsn).path.lstrip("/").endswith("_test"):
        pytest.fail("VLOOPER_TEST_DB_DSN must point at a disposable database ending in _test")
    return dsn


def test_migrations_are_idempotent() -> None:
    dsn = _test_dsn()

    async def scenario() -> None:
        conn = await asyncpg.connect(dsn)
        try:
            await conn.execute("DROP SCHEMA public CASCADE")
            await conn.execute("CREATE SCHEMA public")
        finally:
            await conn.close()

        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=2)
        try:
            assert await migrate(pool) == ["0001_init.sql", "0002_pipeline.sql"]
            assert await migrate(pool) == []
            async with pool.acquire() as c:
                rows = await c.fetch("SELECT filename FROM schema_migrations ORDER BY filename")
                assert [row["filename"] for row in rows] == ["0001_init.sql", "0002_pipeline.sql"]
                for table in ("tasks", "runs", "seen_comments", "tg_messages", "kv"):
                    exists = await c.fetchval(
                        "SELECT to_regclass($1) IS NOT NULL", f"public.{table}"
                    )
                    assert exists, table
                run_columns = {
                    row["column_name"]
                    for row in await c.fetch(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'runs'"
                    )
                }
                assert {"reason", "check_output"} <= run_columns
        finally:
            await pool.close()

    asyncio.run(scenario())
