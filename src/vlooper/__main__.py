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
from vlooper.pipeline.task import StatusCallback, TaskPipeline
from vlooper.state import task_lease
from vlooper.telegram.bot import TelegramApp
from vlooper.telegram.control import Control

log = logging.getLogger("vlooper")


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def _worker_loop(
    settings: Settings,
    repos: ReposConfig,
    pool: asyncpg.Pool,
    gh: Gh,
    scanner: Scanner,
    control: Control,
    notify: StatusCallback,
    stop: asyncio.Event,
) -> None:
    workflow = TaskPipeline(
        pool=pool,
        settings=settings,
        repos=repos,
        gh=gh,
        runner=OpenCodeRunner(data_dir=settings.data_dir, api_key=settings.deepseek_api_key),
        notify=notify,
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
            task = None if control.paused else await next_new_task(pool)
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
            cancel = control.begin(task.id)
            if stop.is_set():
                cancel.set()
            try:
                await workflow.run(task.id, cancel=cancel)
            except Exception:
                log.exception("task failed outside the pipeline", extra={"task_id": task.id})
            finally:
                control.end(task.id)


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
        scanner = Scanner(
            pool,
            gh,
            repos,
            whitelist=settings.author_whitelist,
            bot_login=settings.bot_login,
        )
        control = Control()
        telegram = TelegramApp(
            settings=settings,
            pool=pool,
            gh=gh,
            scanner=scanner,
            control=control,
        )
        runner = web.AppRunner(create_app(pool))
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", settings.http_port).start()
        log.info("vlooper started", extra={"port": settings.http_port, "migrations": applied})
        await telegram.start()
        worker = asyncio.create_task(
            _worker_loop(
                settings,
                repos,
                pool,
                gh,
                scanner,
                control,
                telegram.notifier.notify_task,
                stop,
            ),
            name="worker",
        )
        try:
            await stop.wait()
        finally:
            stop.set()
            control.stop_current()
            try:
                await worker
            finally:
                try:
                    await telegram.close()
                finally:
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
