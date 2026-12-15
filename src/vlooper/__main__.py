"""Entrypoint: configuration, database migrations, HTTP server, worker."""

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Awaitable, Callable, Mapping

import asyncpg
from aiohttp import web

from vlooper.agent.opencode import OpenCodeRunner
from vlooper.config import ReposConfig, Settings, load_repos, load_settings
from vlooper.db import create_pool, get_task, migrate, next_new_task
from vlooper.github.client import Gh, GhAuthError, GhRateLimitError, rate_limit_delay
from vlooper.github.scanner import Scanner
from vlooper.http import create_app
from vlooper.logging import configure_logging, redact
from vlooper.maintenance import Maintenance
from vlooper.model_providers import load_model_providers
from vlooper.models import State, Task, Trigger
from vlooper.pipeline.task import StatusCallback, TaskPipeline
from vlooper.state import MERGE_WAIT_STATES, task_lease
from vlooper.telegram.bot import TelegramApp
from vlooper.telegram.control import Control

log = logging.getLogger("vlooper")


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def _select_resume(
    pool: asyncpg.Pool, triggers: list[Trigger]
) -> tuple[Task, list[Trigger]] | None:
    grouped: dict[int, list[Trigger]] = {}
    for trigger in triggers:
        if trigger.source in ("T2", "T4") and trigger.comment_id is not None:
            grouped.setdefault(trigger.task_id, []).append(trigger)
    for task_id, items in grouped.items():
        task = await get_task(pool, task_id)
        if task is None:
            continue
        if task.state is State.BLOCKED:
            answers = [item for item in items if item.source == "T4"]
            if answers:
                return task, answers
        elif task.state in MERGE_WAIT_STATES:
            feedback = [item for item in items if item.source == "T2"]
            if feedback:
                return task, feedback
    return None


async def _worker_loop(
    settings: Settings,
    repos: ReposConfig,
    pool: asyncpg.Pool,
    gh: Gh,
    scanner: Scanner,
    control: Control,
    notify: StatusCallback,
    alert: Callable[[str, str], Awaitable[None]],
    stop: asyncio.Event,
    *,
    provider_env: Mapping[str, str],
    model_default: str,
    model_escalated: str,
) -> None:
    workflow = TaskPipeline(
        pool=pool,
        settings=settings,
        repos=repos,
        gh=gh,
        runner=OpenCodeRunner(data_dir=settings.data_dir, provider_env=provider_env),
        model_default=model_default,
        model_escalated=model_escalated,
        notify=notify,
        alert=alert,
        block=control.block,
    )
    try:
        recovered = await workflow.recover()
        if recovered:
            log.info("recovered interrupted tasks", extra={"count": len(recovered)})
    except Exception:
        log.exception("crash recovery failed")
    while not stop.is_set():
        if control.blocked:
            await _wait(stop, settings.poll_interval)
            continue
        try:
            triggers = await scanner.scan()
            resume = None if control.paused else await _select_resume(pool, triggers)
            task = None if control.paused or resume is not None else await next_new_task(pool)
        except GhRateLimitError as exc:
            delay = rate_limit_delay(exc.reset_at, fallback=settings.poll_interval)
            log.warning("github rate limited; backing off", extra={"retry_after": delay})
            await _wait(stop, delay)
            continue
        except GhAuthError as exc:
            control.block("github_auth")
            log.error("github authentication failed", extra={"error": str(exc)})
            try:
                await alert(
                    "github_auth",
                    "GitHub authentication failed; intake stopped. Fix credentials and restart. "
                    f"{redact(str(exc))}",
                )
            except Exception:
                log.exception("github auth alert failed")
            continue
        except Exception:
            log.exception("github scan failed")
            await _wait(stop, settings.poll_interval)
            continue
        if task is None and resume is None:
            await _wait(stop, settings.poll_interval)
            continue
        current = resume[0] if resume is not None else task
        assert current is not None
        work_triggers = resume[1] if resume is not None else []
        async with task_lease(pool, current.id) as held:
            if not held:
                await _wait(stop, settings.poll_interval)
                continue
            cancel = control.begin(current.id)
            if stop.is_set():
                cancel.set()
            try:
                await workflow.run(current.id, triggers=work_triggers, cancel=cancel)
            except Exception:
                log.exception("task failed outside the pipeline", extra={"task_id": current.id})
            else:
                for trigger in work_triggers:
                    try:
                        await scanner.mark_seen(trigger)
                    except Exception:
                        log.exception(
                            "trigger acknowledgement failed",
                            extra={"task_id": current.id},
                        )
            finally:
                control.end(current.id)


async def _serve(settings: Settings, repos: ReposConfig) -> None:
    providers = load_model_providers(settings.model_providers_path)
    provider_env = providers.active_env(os.environ)
    log.info(
        "model providers loaded",
        extra={
            "default_model": providers.default_model,
            "escalated_model": providers.escalated_model,
            "providers": sorted(providers.providers),
        },
    )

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
        maintenance = Maintenance(
            pool=pool,
            settings=settings,
            control=control,
            gh=gh,
            alert=telegram.notifier.alert,
            check_interval=float(settings.poll_interval),
        )
        housekeeping = asyncio.create_task(maintenance.loop(stop), name="maintenance")
        worker = asyncio.create_task(
            _worker_loop(
                settings,
                repos,
                pool,
                gh,
                scanner,
                control,
                telegram.notifier.notify_task,
                telegram.notifier.alert,
                stop,
                provider_env=provider_env,
                model_default=providers.default_model,
                model_escalated=providers.escalated_model,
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
                    await housekeeping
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
