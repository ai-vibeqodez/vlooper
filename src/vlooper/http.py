"""Internal HTTP server: health and Prometheus metrics."""

import asyncpg
from aiohttp import web

_POOL: web.AppKey[asyncpg.Pool] = web.AppKey("pool", asyncpg.Pool)

_METRICS = """# HELP vlooper_up Whether the worker process is alive.
# TYPE vlooper_up gauge
vlooper_up 1
"""


async def health(request: web.Request) -> web.Response:
    try:
        await request.app[_POOL].fetchval("SELECT 1")
    except Exception:
        return web.json_response({"status": "unavailable"}, status=503)
    return web.json_response({"status": "ok"})


async def metrics(_request: web.Request) -> web.Response:
    return web.Response(
        text=_METRICS,
        headers={"Content-Type": "text/plain; version=0.0.4; charset=utf-8"},
    )


def create_app(pool: asyncpg.Pool) -> web.Application:
    app = web.Application()
    app[_POOL] = pool
    app.router.add_get("/health", health)
    app.router.add_get("/metrics", metrics)
    return app
