import asyncio
import os
from collections.abc import Iterator
from urllib.parse import urlparse

import pytest

from vlooper.db import create_pool, migrate

_TABLES = "tasks, runs, seen_comments, tg_messages, kv"


def _test_dsn() -> str:
    dsn = os.environ.get("VLOOPER_TEST_DB_DSN")
    if not dsn:
        pytest.fail("VLOOPER_TEST_DB_DSN is not set; run `make db-up` first")
    if not urlparse(dsn).path.lstrip("/").endswith("_test"):
        pytest.fail("VLOOPER_TEST_DB_DSN must point at a disposable database ending in _test")
    return dsn


async def _reset(dsn: str) -> None:
    pool = await create_pool(dsn)
    try:
        await migrate(pool)
        await pool.execute(f"TRUNCATE {_TABLES} RESTART IDENTITY CASCADE")
    finally:
        await pool.close()


@pytest.fixture
def clean_db() -> Iterator[str]:
    dsn = _test_dsn()
    asyncio.run(_reset(dsn))
    yield dsn
    asyncio.run(_reset(dsn))
