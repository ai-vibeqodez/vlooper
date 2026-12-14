"""Implement/fix agent runs and the check/fix loop."""

from __future__ import annotations

import asyncio
import logging
import secrets
from typing import TYPE_CHECKING

import asyncpg

from vlooper.agent.guard import LoopGuard
from vlooper.agent.opencode import OpenCodeRunner
from vlooper.agent.prompts import fix_prompt, implement_prompt, prompt_hash
from vlooper.config import Settings
from vlooper.db import finish_run, kv_pop, record_attempt, set_run_check_output, start_run
from vlooper.failures import retryable_provider_error, run_stop_reason
from vlooper.models import RunResult, RunUsage, State, Task
from vlooper.pipeline.checks import CheckResult, run_check
from vlooper.pipeline.delivery import Prepared
from vlooper.pipeline.workspace import discard_changes, progress_state
from vlooper.state import StopReason

if TYPE_CHECKING:
    from vlooper.pipeline.task import TaskPipeline

log = logging.getLogger(__name__)


class AgentRunError(RuntimeError):
    """The OpenCode process could not be started or recorded."""


class Executor:
    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        settings: Settings,
        runner: OpenCodeRunner,
        model_default: str,
        model_escalated: str,
    ) -> None:
        self._pool = pool
        self._settings = settings
        self._runner = runner
        self._model_default = model_default
        self._model_escalated = model_escalated

    async def implement(
        self,
        pipeline: TaskPipeline,
        task: Task,
        prepared: Prepared,
        guard: LoopGuard,
        cancel: asyncio.Event | None,
    ) -> tuple[Task, str, int]:
        command = prepared.check.command if prepared.check else "none (no check detected)"
        prompt = implement_prompt(
            issue_title=prepared.details.title,
            issue_body=prepared.details.body,
            default_branch=prepared.details.default_branch,
            check_command=command,
            hints=await self.take_hints(task.id),
        )
        task, result, run_id = await self.agent_run(
            task, prepared, role="implement", prompt=prompt, guard=guard, cancel=cancel
        )
        if result.outcome != "completed":
            await pipeline._stop(
                task,
                run_stop_reason(result, guard),
                prepared=prepared,
                summary=result.summary,
                check=None,
            )
        task = await pipeline._transition(task, State.CHECKING)
        return task, result.summary, run_id

    async def check_loop(
        self,
        pipeline: TaskPipeline,
        task: Task,
        prepared: Prepared,
        guard: LoopGuard,
        cancel: asyncio.Event | None,
        summary: str,
        run_id: int,
    ) -> tuple[Task, str, CheckResult | None]:
        check: CheckResult | None = None
        while True:
            if cancel is not None and cancel.is_set():
                await pipeline._stop(
                    task,
                    StopReason.CANCELLED,
                    prepared=prepared,
                    summary=summary,
                    check=check,
                )
            if prepared.check is None:
                log.info("no automated checks found", extra={"task_id": task.id})
                await pipeline._notify(task, "no automated checks found")
                trip = guard.check()
                if trip is not None:
                    await pipeline._stop(
                        task, trip.value, prepared=prepared, summary=summary, check=None
                    )
                return task, summary, None
            check = await run_check(prepared.check, prepared.workspace)
            await set_run_check_output(self._pool, run_id, check.output_tail)
            if not check.passed:
                trip = guard.record_failure(check.command, check.output_tail)
                if trip is None:
                    trip = guard.check()
                if trip is not None:
                    await pipeline._stop(
                        task, trip.value, prepared=prepared, summary=summary, check=check
                    )
                if task.fix_rounds >= self._settings.max_fix_rounds:
                    await pipeline._stop(
                        task,
                        StopReason.FIX_ROUNDS,
                        prepared=prepared,
                        summary=summary,
                        check=check,
                    )
                task = await pipeline._transition(task, State.FIXING, increment_fix_rounds=True)
                prompt = fix_prompt(
                    failing_command=check.command,
                    exit_code=check.exit_code,
                    output_tail=check.output_tail,
                    previous_summary=summary,
                    hints=await self.take_hints(task.id),
                )
                task, result, run_id = await self.agent_run(
                    task, prepared, role="fix", prompt=prompt, guard=guard, cancel=cancel
                )
                if result.outcome != "completed":
                    await pipeline._stop(
                        task,
                        run_stop_reason(result, guard),
                        prepared=prepared,
                        summary=result.summary,
                        check=check,
                    )
                summary = result.summary
                task = await pipeline._transition(task, State.CHECKING)
                continue
            trip = guard.check()
            if trip is not None:
                await pipeline._stop(
                    task, trip.value, prepared=prepared, summary=summary, check=check
                )
            return task, summary, check

    async def take_hints(self, task_id: int) -> list[str]:
        value = await kv_pop(self._pool, f"hint:{task_id}")
        if not isinstance(value, list):
            return []
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]

    async def agent_run(
        self,
        task: Task,
        prepared: Prepared,
        *,
        role: str,
        prompt: str,
        guard: LoopGuard,
        cancel: asyncio.Event | None,
    ) -> tuple[Task, RunResult, int]:
        session = task.session_id or f"ses_{secrets.token_hex(12)}"
        attempt = task.attempts + 1
        model = self._model_default if attempt <= 2 else self._model_escalated
        task = await record_attempt(self._pool, task.id, session)
        result, run_id = await self._recorded_run(
            task,
            prepared,
            role=role,
            agent="vlooper",
            model=model,
            session=session,
            prompt=prompt,
            guard=guard,
            cancel=cancel,
        )
        return task, result, run_id

    async def review_run(
        self,
        task: Task,
        prepared: Prepared,
        *,
        prompt: str,
        session: str,
        guard: LoopGuard,
        cancel: asyncio.Event | None,
    ) -> tuple[RunResult, int]:
        return await self._recorded_run(
            task,
            prepared,
            role="review",
            agent="plan",
            model=self._model_escalated,
            session=session,
            prompt=prompt,
            guard=guard,
            cancel=cancel,
            discard_dirty=True,
        )

    async def _recorded_run(
        self,
        task: Task,
        prepared: Prepared,
        *,
        role: str,
        agent: str,
        model: str,
        session: str,
        prompt: str,
        guard: LoopGuard,
        cancel: asyncio.Event | None,
        discard_dirty: bool = False,
    ) -> tuple[RunResult, int]:
        async def progress() -> str:
            return await progress_state(prepared.workspace)

        for attempt in range(2):
            run_id = await start_run(
                self._pool,
                task.id,
                role=role,
                model=model,
                session_id=session,
                prompt_hash=prompt_hash(prompt),
            )
            try:
                result = await self._runner.run(
                    task_id=task.id,
                    run_id=run_id,
                    title=prepared.details.title,
                    prompt=prompt,
                    model=model,
                    cwd=prepared.workspace,
                    session_id=session,
                    agent=agent,
                    guard=guard,
                    cancel=cancel,
                    progress=progress,
                )
            except Exception as exc:
                await finish_run(
                    self._pool,
                    run_id,
                    outcome="failed",
                    reason="agent_error",
                    model=model,
                    session_id=session,
                    usage=RunUsage(),
                    log_path="",
                )
                raise AgentRunError(str(exc)) from exc
            reason = result.reason
            if discard_dirty and await discard_changes(prepared.workspace):
                log.warning("reviewer modified the workspace", extra={"task_id": task.id})
                if reason is None:
                    reason = "reviewer_violation"
            await finish_run(
                self._pool,
                run_id,
                outcome=result.outcome,
                reason=reason,
                model=model,
                session_id=session,
                usage=result.usage,
                log_path=str(result.transcript_path),
            )
            log.info(
                "agent run finished",
                extra={
                    "task_id": task.id,
                    "run_id": run_id,
                    "state": task.state.value,
                    "role": role,
                    "model": model,
                    "outcome": result.outcome,
                    "cost": result.usage.cost_usd,
                },
            )
            if (
                attempt == 0
                and result.outcome != "completed"
                and retryable_provider_error(result.error)
            ):
                log.warning(
                    "retrying transient provider error",
                    extra={"task_id": task.id, "run_id": run_id, "error": result.error},
                )
                continue
            return result, run_id
        raise AssertionError("unreachable")
