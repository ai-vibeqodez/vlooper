import asyncio
from typing import cast

import asyncpg
from aiohttp.test_utils import TestClient, TestServer

from vlooper.http import create_app


class _FakePool:
    def __init__(self, ok: bool) -> None:
        self._ok = ok

    async def fetchval(self, query: str) -> object:
        if not self._ok:
            raise OSError("database down")
        return 1


def test_health_ok_and_metrics() -> None:
    async def scenario() -> None:
        app = create_app(cast(asyncpg.Pool, _FakePool(ok=True)))
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/health")
            assert response.status == 200
            assert await response.json() == {"status": "ok"}
            response = await client.get("/metrics")
            assert response.status == 200
            assert "vlooper_up 1" in await response.text()

    asyncio.run(scenario())


def test_health_reports_database_failure() -> None:
    async def scenario() -> None:
        app = create_app(cast(asyncpg.Pool, _FakePool(ok=False)))
        async with TestClient(TestServer(app)) as client:
            response = await client.get("/health")
            assert response.status == 503

    asyncio.run(scenario())
