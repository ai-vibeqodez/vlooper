"""Per-task orchestrator: lifecycle, failure handling, crash recovery."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import NoReturn

import asyncpg

from vlooper.agent.guard import GuardLimits, LoopGuard
from vlooper.agent.opencode import OpenCodeRunner
from vlooper.config import ReposConfig, Settings
from vlooper.db import get_task, interrupt_open_runs, tasks_in_states
from vlooper.github.client import Gh, GhError
from vlooper.github.fork import GitError, PushRejectedError, RebaseConflictError
from vlooper.models import State, Task
from vlooper.pipeline.checks import CheckResult
from vlooper.pipeline.delivery import (
    Delivery,
    NoChangesError,
    Prepared,
)
from vlooper.pipeline.execute import AgentRunError, Executor
from vlooper.pipeline.reviewer import Reviewer
from vlooper.pipeline.workspace import prune_workspaces, workspace_path
from vlooper.state import (
    ACTIVE_STATES,
    RECOVERABLE_STATES,
    StopReason,
    task_lease,
    transition,
)

log = logging.getLogger(__name__)

StatusCallback = Callable[[Task, str | None], Awaitable[None]]
AlertCallback = Callable[[str, str], Awaitable[None]]
BlockCallback = Callable[[str], None]


class _PipelineStopped(Exception):
    def __init__(self, task: Task) -> None:
        super().__init__(task.state.value)
        self.task = task


class TaskPipeline:
    """Runs one task at a time through the implementation pipeline."""

    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        settings: Settings,
        repos: ReposConfig,
        gh: Gh,
        runner: OpenCodeRunner,
        model_default: str,
        model_escalated: str,
        notify: StatusCallback | None = None,
        alert: AlertCallback | None = None,
        block: BlockCallback | None = None,
    ) -> None:
        self._pool = pool
        self._settings = settings
        self._callback = notify
        self._alert = alert
        self._block = block
        self._delivery = Delivery(pool=pool, settings=settings, repos=repos, gh=gh)
        self._executor = Executor(
            pool=pool,
            settings=settings,
            runner=runner,
            model_default=model_default,
            model_escalated=model_escalated,
        )
        self._reviewer = Reviewer(settings=settings, gh=gh, executor=self._executor)

    async def run(self, task_id: int, *, cancel: asyncio.Event | None = None) -> Task:
        task = await get_task(self._pool, task_id)
        if task is None:
            raise LookupError(f"task {task_id} not found")
        if task.state is not State.NEW:
            raise ValueError(f"task {task_id} is {task.state.value}, not NEW")
        guard = LoopGuard(GuardLimits.from_settings(self._settings))
        log.info("task started", extra={"task_id": task.id, "repo": task.repo})
        try:
            return await self._run_task(task, guard, cancel)
        except _PipelineStopped as stopped:
            log.info(
                "task stopped",
                extra={"task_id": stopped.task.id, "reason": stopped.task.last_error},
            )
            return stopped.task

    async def _run_task(self, task: Task, guard: LoopGuard, cancel: asyncio.Event | None) -> Task:
        prepared: Prepared | None = None
        summary = ""
        check: CheckResult | None = None
        try:
            task = await self._transition(task, State.PREPARING)
            prepared = await self._delivery.prepare(task)
            task = await self._transition(task, State.IMPLEMENTING)
            await self._delivery.comment(task, "vLooper started work on this task.")
            task, summary, run_id = await self._executor.implement(
                self, task, prepared, guard, cancel
            )
            task, summary, check = await self._executor.check_loop(
                self, task, prepared, guard, cancel, summary, run_id
            )
            task = await self._transition(task, State.PUSHING)
            task = await self._delivery.push_and_open(task, prepared, summary, check)
            if task.pr_number is None:
                raise GhError("draft PR was not recorded")
            task = await self._transition(task, State.PR_OPEN, pr_number=task.pr_number)
            return await self._reviewer.review_loop(
                self, task, prepared, guard, cancel, summary, check
            )
        except _PipelineStopped:
            raise
        except RebaseConflictError as exc:
            files = ", ".join(exc.files) or "unknown files"
            await self._stop(
                task,
                StopReason.REBASE_CONFLICT,
                prepared=prepared,
                summary=summary,
                check=check,
                detail=f"Conflicting files: {files}",
            )
        except PushRejectedError as exc:
            log.warning("push rejected after retry", extra={"task_id": task.id, "error": exc})
            await self._stop(
                task,
                StopReason.PUSH_REJECTED,
                prepared=prepared,
                summary=summary,
                check=check,
            )
        except NoChangesError:
            await self._stop(
                task,
                StopReason.NO_CHANGES,
                prepared=prepared,
                summary=summary,
                check=check,
            )
        except AgentRunError as exc:
            log.warning("agent run failed", extra={"task_id": task.id, "error": exc})
            await self._stop(
                task,
                StopReason.AGENT_ERROR,
                prepared=prepared,
                summary=summary,
                check=check,
            )
        except GitError as exc:
            log.warning("git failure", extra={"task_id": task.id, "error": exc})
            await self._stop(
                task,
                StopReason.GIT_ERROR,
                prepared=prepared,
                summary=summary,
                check=check,
            )
        except GhError as exc:
            log.warning("github failure", extra={"task_id": task.id, "error": exc})
            await self._stop(
                task,
                StopReason.GITHUB_ERROR,
                prepared=prepared,
                summary=summary,
                check=check,
            )
        except Exception:
            log.exception("unexpected pipeline failure", extra={"task_id": task.id})
            await self._stop(
                task,
                StopReason.UNEXPECTED,
                prepared=prepared,
                summary=summary,
                check=check,
            )

    async def _stop(
        self,
        task: Task,
        reason: StopReason | str,
        *,
        prepared: Prepared | None,
        summary: str,
        check: CheckResult | None,
        detail: str | None = None,
    ) -> NoReturn:
        reason_value = str(reason)
        if reason_value == StopReason.BILLING.value:
            if self._block is not None:
                self._block(StopReason.BILLING.value)
            await self._billing_alert(task)
        stopped = await transition(self._pool, task.id, State.STOPPED, reason=reason_value)
        if prepared is not None:
            try:
                stopped = await self._delivery.push_wip(
                    stopped, prepared, reason_value, summary, check
                )
            except Exception:
                log.exception("could not push WIP", extra={"task_id": task.id})
        message = f"vLooper stopped: `{reason_value}`."
        if detail:
            message = f"{message}\n\n{self._delivery.safe(detail)}"
        await self._delivery.comment(stopped, message, on_pr=True)
        await self._notify(stopped, reason_value)
        raise _PipelineStopped(stopped)

    async def _billing_alert(self, task: Task) -> None:
        if self._alert is None:
            return
        try:
            await self._alert(
                "billing",
                f"DeepSeek billing error (402) in task #{task.id}; intake stopped. "
                "Top up and use /resume.",
            )
        except Exception:
            log.exception("billing alert failed", extra={"task_id": task.id})

    async def _transition(
        self,
        task: Task,
        target: State,
        *,
        reason: str | None = None,
        pr_number: int | None = None,
        increment_fix_rounds: bool = False,
        increment_review_rounds: bool = False,
    ) -> Task:
        updated = await transition(
            self._pool,
            task.id,
            target,
            reason=reason,
            pr_number=pr_number,
            increment_fix_rounds=increment_fix_rounds,
            increment_review_rounds=increment_review_rounds,
        )
        await self._notify(updated, reason)
        return updated

    async def _notify(self, task: Task, note: str | None) -> None:
        if self._callback is None:
            return
        try:
            await self._callback(task, note)
        except Exception:
            log.exception("status callback failed", extra={"task_id": task.id})

    async def recover(self) -> list[Task]:
        recovered: list[Task] = []
        for task in await tasks_in_states(self._pool, RECOVERABLE_STATES):
            async with task_lease(self._pool, task.id) as held:
                if not held:
                    continue
                current = await get_task(self._pool, task.id)
                if current is None or current.state not in RECOVERABLE_STATES:
                    continue
                stopped = await transition(
                    self._pool,
                    current.id,
                    State.STOPPED,
                    reason=StopReason.CRASH.value,
                )
                await interrupt_open_runs(self._pool, stopped.id, reason=StopReason.CRASH.value)
                stopped = await self._recover_wip(stopped)
                await self._notify(stopped, StopReason.CRASH.value)
                recovered.append(stopped)
        await self._prune()
        return recovered

    async def _recover_wip(self, task: Task) -> Task:
        workspace = workspace_path(self._settings.workspace_dir, task.repo, task.kind, task.number)
        if not task.branch or not (workspace / ".git").is_dir():
            return task
        try:
            details = await self._delivery.details(task)
            prepared = Prepared(details=details, workspace=workspace, check=None)
            return await self._delivery.push_wip(task, prepared, StopReason.CRASH.value, "", None)
        except Exception:
            log.exception("crash WIP recovery failed", extra={"task_id": task.id})
            return task

    async def _prune(self) -> None:
        active = await tasks_in_states(self._pool, ACTIVE_STATES)
        protected = {
            workspace_path(self._settings.workspace_dir, item.repo, item.kind, item.number)
            for item in active
        }
        removed = prune_workspaces(self._settings.workspace_dir, protected=protected)
        if removed:
            log.info("workspaces pruned", extra={"count": len(removed)})
