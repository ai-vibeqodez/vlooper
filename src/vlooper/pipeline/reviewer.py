"""Automated reviewer: plan-agent run, verdict validation, review post and fix loop."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from vlooper.agent.guard import LoopGuard
from vlooper.agent.prompts import review_fix_prompt, review_prompt, review_retry_prompt
from vlooper.config import Settings
from vlooper.failures import run_stop_reason
from vlooper.github.client import Gh, GhError
from vlooper.github.pr import ReviewVerdict, mark_ready, post_review
from vlooper.models import RunResult, State, Task
from vlooper.pipeline.checks import CheckResult
from vlooper.pipeline.delivery import Prepared
from vlooper.pipeline.execute import Executor
from vlooper.pipeline.report import describe_checks, sanitize_text
from vlooper.pipeline.workspace import diff
from vlooper.state import StopReason

if TYPE_CHECKING:
    from vlooper.pipeline.task import TaskPipeline

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Verdict:
    verdict: ReviewVerdict
    summary: str
    body: str
    blocking: tuple[str, ...]
    nits: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReviewOutcome:
    run: RunResult
    run_id: int
    verdict: Verdict | None


def _strings(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return tuple(value)


def _body(summary: str, blocking: tuple[str, ...], nits: tuple[str, ...]) -> str:
    parts = [summary.strip() or "No summary was returned by the reviewer."]
    if blocking:
        parts.append("Blocking:\n" + "\n".join(f"- {item}" for item in blocking))
    if nits:
        parts.append("Nits:\n" + "\n".join(f"- {item}" for item in nits))
    return "\n\n".join(parts)


def parse_verdict(text: str) -> Verdict | None:
    try:
        data = json.loads(text.strip())
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("verdict")
    verdict: ReviewVerdict
    if value == "approve":
        verdict = "approve"
    elif value == "request_changes":
        verdict = "request_changes"
    else:
        return None
    summary = data.get("summary")
    blocking = _strings(data.get("blocking"))
    nits = _strings(data.get("nits"))
    if not isinstance(summary, str) or blocking is None or nits is None:
        return None
    clean = summary.strip()
    return Verdict(
        verdict=verdict,
        summary=clean,
        body=_body(clean, blocking, nits),
        blocking=blocking,
        nits=nits,
    )


class Reviewer:
    def __init__(
        self,
        *,
        settings: Settings,
        gh: Gh,
        executor: Executor,
    ) -> None:
        self._settings = settings
        self._gh = gh
        self._executor = executor

    async def review(
        self,
        task: Task,
        prepared: Prepared,
        check: CheckResult | None,
        guard: LoopGuard,
        cancel: asyncio.Event | None,
    ) -> ReviewOutcome:
        if task.pr_number is None:
            raise GhError("cannot review a task without a pull request number")
        pr_number = task.pr_number
        base_ref = f"upstream/{prepared.details.default_branch}"
        patch = await diff(prepared.workspace, base_ref)
        prompt = review_prompt(
            issue_title=prepared.details.title,
            issue_body=prepared.details.body,
            diff=patch,
            check_summary=describe_checks(check),
        )
        session = f"ses_{secrets.token_hex(12)}"
        result, run_id = await self._executor.review_run(
            task, prepared, prompt=prompt, session=session, guard=guard, cancel=cancel
        )
        verdict: Verdict | None = None
        if result.outcome == "completed":
            verdict = parse_verdict(result.summary)
            if verdict is None:
                retry = review_retry_prompt(previous_answer=result.summary)
                result, run_id = await self._executor.review_run(
                    task, prepared, prompt=retry, session=session, guard=guard, cancel=cancel
                )
                if result.outcome == "completed":
                    verdict = parse_verdict(result.summary)
                    if verdict is None:
                        raw = result.summary.strip() or "The reviewer returned an invalid answer."
                        verdict = Verdict(
                            verdict="request_changes",
                            summary=raw,
                            body=raw,
                            blocking=(),
                            nits=(),
                        )
        if verdict is not None:
            verdict = replace(verdict, body=self._safe(verdict.body))
            await post_review(
                self._gh,
                task.repo,
                self._settings.org,
                pr_number,
                verdict.verdict,
                verdict.body,
            )
            if verdict.verdict == "approve":
                await mark_ready(
                    self._gh,
                    task.repo,
                    self._settings.org,
                    pr_number,
                )
        return ReviewOutcome(run=result, run_id=run_id, verdict=verdict)

    async def review_loop(
        self,
        pipeline: TaskPipeline,
        task: Task,
        prepared: Prepared,
        guard: LoopGuard,
        cancel: asyncio.Event | None,
        summary: str,
        check: CheckResult | None,
    ) -> Task:
        while True:
            task = await pipeline._transition(task, State.REVIEWING)
            outcome = await self.review(task, prepared, check, guard, cancel)
            if outcome.verdict is None:
                await pipeline._stop(
                    task,
                    run_stop_reason(outcome.run, guard),
                    prepared=prepared,
                    summary=summary,
                    check=check,
                )
            verdict = outcome.verdict
            assert verdict is not None
            if verdict.verdict == "approve":
                return await pipeline._transition(task, State.READY)
            if task.review_rounds >= self._settings.max_review_rounds:
                await pipeline._stop(
                    task,
                    StopReason.REVIEW_ROUNDS,
                    prepared=prepared,
                    summary=summary,
                    check=check,
                )
            task = await pipeline._transition(
                task, State.FIXING_REVIEW, increment_review_rounds=True
            )
            prompt = review_fix_prompt(
                review_body=verdict.body,
                previous_summary=summary,
                hints=await self._executor.take_hints(task.id),
            )
            task, result, run_id = await self._executor.agent_run(
                task, prepared, role="fix", prompt=prompt, guard=guard, cancel=cancel
            )
            if result.outcome != "completed":
                await pipeline._stop(
                    task,
                    run_stop_reason(result, guard),
                    prepared=prepared,
                    summary=summary,
                    check=check,
                )
            summary = result.summary
            task = await pipeline._transition(task, State.CHECKING)
            task, summary, check = await self._executor.check_loop(
                pipeline, task, prepared, guard, cancel, summary, run_id
            )
            task = await pipeline._transition(task, State.PUSHING)
            task = await pipeline._delivery.push_and_open(task, prepared, summary, check)
            if task.pr_number is None:
                raise GhError("draft PR was not recorded")
            task = await pipeline._transition(task, State.PR_OPEN, pr_number=task.pr_number)

    def _safe(self, text: str) -> str:
        return sanitize_text(
            text,
            data_dir=self._settings.data_dir,
            workspace_dir=self._settings.workspace_dir,
        )
