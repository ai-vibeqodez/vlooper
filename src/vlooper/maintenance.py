"""Scheduled housekeeping: workspace/log retention, the disk guard and merge polling."""

import asyncio
import contextlib
import logging
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

import asyncpg

from vlooper.config import Settings
from vlooper.db import tasks_in_states
from vlooper.github.client import Gh
from vlooper.github.pr import pr_status
from vlooper.models import State
from vlooper.pipeline.workspace import prune_workspaces, workspace_path
from vlooper.state import MERGE_WAIT_STATES, PROTECTED_STATES, transition
from vlooper.telegram.control import Control

log = logging.getLogger(__name__)

_DISK_BLOCK = "disk_low"


def disk_free_bytes(path: Path) -> int:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        usage = shutil.disk_usage("/")
    return usage.free


def prune_logs(
    root: Path,
    *,
    protected: set[int],
    max_age_days: float = 7.0,
    now: float | None = None,
) -> list[Path]:
    """Remove transcript files older than the retention window, keeping active tasks."""
    if not root.is_dir():
        return []
    current = time.time() if now is None else now
    removed: list[Path] = []
    for task_dir in root.iterdir():
        if not task_dir.is_dir() or task_dir.is_symlink():
            continue
        try:
            task_id = int(task_dir.name)
        except ValueError:
            continue
        if task_id in protected:
            continue
        for path in task_dir.iterdir():
            if not path.is_file() or path.is_symlink():
                continue
            if current - path.stat().st_mtime <= max_age_days * 86400:
                continue
            path.unlink()
            removed.append(path)
        if not any(task_dir.iterdir()):
            task_dir.rmdir()
    return removed


class Maintenance:
    """Prunes old data and blocks intake while disk space is below the guard."""

    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        settings: Settings,
        control: Control,
        gh: Gh,
        alert: Callable[[str, str], Awaitable[None]] | None = None,
        check_interval: float = 60.0,
        prune_interval: float = 3600.0,
        min_free_gib: float = 5.0,
    ) -> None:
        if check_interval <= 0 or prune_interval <= 0:
            raise ValueError("maintenance intervals must be positive")
        if min_free_gib <= 0:
            raise ValueError("min_free_gib must be positive")
        self._pool = pool
        self._settings = settings
        self._control = control
        self._gh = gh
        self._alert = alert
        self._check_interval = check_interval
        self._prune_interval = prune_interval
        self._min_free_gib = min_free_gib
        self._disk_low = False

    async def check_disk(self) -> None:
        free = disk_free_bytes(self._settings.data_dir)
        low = free < self._min_free_gib * 1024**3
        if low:
            self._control.block(_DISK_BLOCK)
            if not self._disk_low:
                self._disk_low = True
                log.warning(
                    "disk below guard",
                    extra={"free_gib": free / 1024**3, "min_free_gib": self._min_free_gib},
                )
                if self._alert is not None:
                    try:
                        await self._alert(
                            "disk",
                            f"Disk free {free / 1024**3:.1f} GiB is below "
                            f"{self._min_free_gib:.1f} GiB; intake stopped.",
                        )
                    except Exception:
                        log.exception("disk alert failed")
            return
        self._control.unblock(_DISK_BLOCK)
        if self._disk_low:
            self._disk_low = False
            log.info("disk recovered", extra={"free_gib": free / 1024**3})

    async def prune(self, *, now: float | None = None) -> tuple[list[Path], list[Path]]:
        active = await tasks_in_states(self._pool, PROTECTED_STATES)
        protected_paths = {
            workspace_path(self._settings.workspace_dir, task.repo, task.kind, task.number)
            for task in active
        }
        removed_workspaces = prune_workspaces(
            self._settings.workspace_dir, protected=protected_paths, now=now
        )
        removed_logs = prune_logs(
            self._settings.data_dir / "logs",
            protected={task.id for task in active},
            now=now,
        )
        if removed_workspaces or removed_logs:
            log.info(
                "retention applied",
                extra={
                    "workspaces": len(removed_workspaces),
                    "logs": len(removed_logs),
                },
            )
        return removed_workspaces, removed_logs

    async def poll_merges(self) -> None:
        tasks = await tasks_in_states(self._pool, MERGE_WAIT_STATES)
        for task in tasks:
            if task.pr_number is None:
                log.warning(
                    "merge poll skipped: task has no pull request",
                    extra={"task_id": task.id},
                )
                continue
            try:
                status = await pr_status(
                    self._gh,
                    task.repo,
                    self._settings.org,
                    task.pr_number,
                )
                if task.state is State.READY:
                    await transition(self._pool, task.id, State.AWAITING_MERGE)
                if status.merged:
                    await transition(self._pool, task.id, State.DONE)
                    log.info(
                        "task completed after merge",
                        extra={"task_id": task.id, "pr_number": task.pr_number},
                    )
            except Exception:
                log.exception("merge poll failed", extra={"task_id": task.id})

    async def loop(self, stop: asyncio.Event) -> None:
        last_prune = float("-inf")
        while not stop.is_set():
            try:
                await self.check_disk()
            except Exception:
                log.exception("disk guard failed")
            try:
                await self.poll_merges()
            except Exception:
                log.exception("merge polling failed")
            now = time.monotonic()
            if now - last_prune >= self._prune_interval:
                try:
                    await self.prune()
                except Exception:
                    log.exception("retention failed")
                last_prune = now
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._check_interval)
