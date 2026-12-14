"""Entrypoint: configuration, database migrations, HTTP server, worker."""

import asyncio
import logging
import signal

from aiohttp import web

from vlooper.config import Settings, load_repos, load_settings
from vlooper.db import create_pool, migrate
from vlooper.http import create_app
from vlooper.logging import configure_logging

log = logging.getLogger("vlooper")


async def _worker_loop(stop: asyncio.Event) -> None:
    # Phase 2 attaches the GitHub scanner here; until then the worker idles.
    await stop.wait()


async def _serve(settings: Settings) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)

    pool = await create_pool(settings.db_dsn)
    try:
        applied = await migrate(pool)
        runner = web.AppRunner(create_app(pool))
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", settings.http_port).start()
        log.info("vlooper started", extra={"port": settings.http_port, "migrations": applied})
        worker = asyncio.create_task(_worker_loop(stop), name="worker")
        try:
            await stop.wait()
        finally:
            stop.set()
            await worker
            await runner.cleanup()
    finally:
        await pool.close()


def main() -> None:
    settings = load_settings()
    configure_logging(settings.log_level)
    try:
        repos = load_repos(settings.repos_path, expected_org=settings.org)
        log.info("repositories loaded", extra={"org": repos.org, "excluded": repos.exclude})
        asyncio.run(_serve(settings))
    except Exception:
        log.exception("vlooper stopped with an error")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
