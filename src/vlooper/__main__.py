"""Entrypoint: configuration, database migrations, HTTP server, worker."""

import asyncio
import contextlib
import logging
import signal

import asyncpg
from aiohttp import web

from vlooper.agent.opencode import OpenCodeRunner
from vlooper.config import ReposConfig, Settings, load_repos, load_settings
from vlooper.db import create_pool, migrate, next_new_task
from vlooper.github.client import Gh
from vlooper.github.scanner import Scanner
from vlooper.http import create_app
from vlooper.logging import configure_logging
from vlooper.pipeline.task import TaskPipeline
from vlooper.state import task_lease

log = logging.getLogger("vlooper")


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def _worker_loop(
    settings: Settings,
    repos: ReposConfig,
    pool: asyncpg.Pool,
    gh: Gh,
    stop: asyncio.Event,
) -> None:
    workflow = TaskPipeline(
        pool=pool,
        settings=settings,
        repos=repos,
        gh=gh,
        runner=OpenCodeRunner(data_dir=settings.data_dir, api_key=settings.deepseek_api_key),
    )
    scanner = Scanner(
        pool,
        gh,
        repos,
        whitelist=settings.author_whitelist,
        bot_login=settings.bot_login,
    )
    try:
        recovered = await workflow.recover()
        if recovered:
            log.info("recovered interrupted tasks", extra={"count": len(recovered)})
    except Exception:
        log.exception("crash recovery failed")
    while not stop.is_set():
        try:
            await scanner.scan()
            task = await next_new_task(pool)
        except Exception:
            log.exception("github scan failed")
            await _wait(stop, settings.poll_interval)
            continue
        if task is None:
            await _wait(stop, settings.poll_interval)
            continue
        async with task_lease(pool, task.id) as held:
            if not held:
                await _wait(stop, settings.poll_interval)
                continue
            try:
                await workflow.run(task.id, cancel=stop)
            except Exception:
                log.exception("task failed outside the pipeline", extra={"task_id": task.id})


async def _serve(settings: Settings, repos: ReposConfig) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)

    pool = await create_pool(settings.db_dsn)
    try:
        applied = await migrate(pool)
        gh = Gh(
            settings.gh_token_engineer.get_secret_value(),
            settings.gh_token_reviewer.get_secret_value(),
        )
        runner = web.AppRunner(create_app(pool))
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", settings.http_port).start()
        log.info("vlooper started", extra={"port": settings.http_port, "migrations": applied})
        worker = asyncio.create_task(_worker_loop(settings, repos, pool, gh, stop), name="worker")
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
        asyncio.run(_serve(settings, repos))
    except Exception:
        log.exception("vlooper stopped with an error")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
