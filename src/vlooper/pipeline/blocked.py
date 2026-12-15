"""Detect an implementer's blocking question and park the task for the owner."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from vlooper.agent.prompts import BLOCKED_MARKER
from vlooper.db import mark_comments_seen
from vlooper.models import State, Task

if TYPE_CHECKING:
    from vlooper.pipeline.task import TaskPipeline

log = logging.getLogger(__name__)


def parse_blocked(summary: str) -> str | None:
    """Return the question when the last non-empty summary line is the marker line."""
    lines = [line.strip() for line in summary.splitlines() if line.strip()]
    if not lines or not lines[-1].startswith(BLOCKED_MARKER):
        return None
    question = lines[-1][len(BLOCKED_MARKER) :].strip()
    return question or None


async def park_blocked(pipeline: TaskPipeline, task: Task, question: str) -> Task:
    """Park the task until an owner comment answers the question on the issue."""
    delivery = pipeline._delivery
    try:
        comments = await delivery._gh.api_all(
            f"repos/{delivery._settings.org}/{task.repo}/issues/{task.number}/comments", {}
        )
        await mark_comments_seen(
            pipeline._pool,
            task.id,
            [int(item["id"]) for item in comments if isinstance(item.get("id"), int)],
        )
    except Exception:
        log.exception("could not snapshot issue comments", extra={"task_id": task.id})
    text = delivery.safe(question)
    task = await pipeline._transition(task, State.BLOCKED, reason=text)
    await delivery.comment(task, f"vLooper is blocked and needs an answer:\n\n{text}")
    return task
