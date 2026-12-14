import asyncio

import pytest

from vlooper.db import create_pool, insert_task, kv_get
from vlooper.models import State
from vlooper.state import (
    LEASE_KEY,
    InvalidTransition,
    TaskNotFound,
    task_lease,
    transition,
)


def test_transitions_are_validated_and_idempotent(clean_db: str) -> None:
    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None
            preparing = await transition(pool, task.id, State.PREPARING)
            assert preparing.state is State.PREPARING
            again = await transition(pool, task.id, State.PREPARING)
            assert again.state is State.PREPARING
            with pytest.raises(InvalidTransition, match="PREPARING -> DONE"):
                await transition(pool, task.id, State.DONE)
            await transition(pool, task.id, State.IMPLEMENTING)
            checking = await transition(pool, task.id, State.CHECKING)
            assert checking.state is State.CHECKING
            fixing = await transition(pool, task.id, State.FIXING, increment_fix_rounds=True)
            assert fixing.fix_rounds == 1
            replay = await transition(pool, task.id, State.FIXING, increment_fix_rounds=True)
            assert replay.fix_rounds == 1
            await transition(pool, task.id, State.CHECKING)
            await transition(pool, task.id, State.PUSHING)
            await transition(pool, task.id, State.PR_OPEN)
            await transition(pool, task.id, State.REVIEWING)
            review_fix = await transition(
                pool, task.id, State.FIXING_REVIEW, increment_review_rounds=True
            )
            assert review_fix.review_rounds == 1
            replay_review = await transition(
                pool, task.id, State.FIXING_REVIEW, increment_review_rounds=True
            )
            assert replay_review.review_rounds == 1
            stopped = await transition(pool, task.id, State.STOPPED, reason="steps")
            assert stopped.last_error == "steps"
            with pytest.raises(TaskNotFound):
                await transition(pool, task.id + 100, State.STOPPED)
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_single_task_lease_and_heartbeat(clean_db: str) -> None:
    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            async with task_lease(pool, 1, heartbeat_seconds=0.01) as first:
                assert first is True
                heartbeat = await kv_get(pool, LEASE_KEY)
                assert heartbeat is not None
                assert heartbeat["task_id"] == 1
                assert "heartbeat_at" in heartbeat
                async with task_lease(pool, 2, heartbeat_seconds=0.01) as second:
                    assert second is False
            assert await kv_get(pool, LEASE_KEY) is None
            async with task_lease(pool, 2, heartbeat_seconds=0.01) as third:
                assert third is True
        finally:
            await pool.close()

    asyncio.run(scenario())
