import asyncio
from pathlib import Path
from typing import Any

import pytest

from tests.fakes import FakeTools
from tests.pipeline_support import REPO, _settings
from vlooper.db import create_pool, get_task, insert_task
from vlooper.github.client import Gh
from vlooper.maintenance import Maintenance
from vlooper.models import State
from vlooper.telegram.control import Control


def _pr_rule(number: int, state: str) -> dict[str, Any]:
    merged = state == "MERGED"
    return {
        "args": ["pr", "view", str(number)],
        "stdout": {
            "state": state,
            "mergedAt": "2026-12-15T00:00:00Z" if merged else None,
            "headRefOid": "abc123",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": [],
        },
    }


@pytest.mark.parametrize(
    ("initial", "pr_state", "expected"),
    [
        (State.READY, "OPEN", State.AWAITING_MERGE),
        (State.READY, "MERGED", State.DONE),
        (State.AWAITING_MERGE, "MERGED", State.DONE),
    ],
)
def test_poll_merges_advances_task_state(
    tmp_path: Path,
    clean_db: str,
    monkeypatch: pytest.MonkeyPatch,
    initial: State,
    pr_state: str,
    expected: State,
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules("gh", [_pr_rule(7, pr_state)])
    settings = _settings(clean_db, tmp_path)

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(
                pool,
                repo=REPO,
                kind="issue",
                number=1,
                state=initial,
                pr_number=7,
            )
            assert task is not None
            maintenance = Maintenance(
                pool=pool,
                settings=settings,
                control=Control(),
                gh=Gh("engineer-token", "reviewer-token"),
            )
            await maintenance.poll_merges()
            updated = await get_task(pool, task.id)
            assert updated is not None and updated.state is expected
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_merge_poll_continues_after_one_pr_fails(
    tmp_path: Path, clean_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules("gh", [_pr_rule(7, "MERGED")])
    settings = _settings(clean_db, tmp_path)

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            broken = await insert_task(
                pool, repo=REPO, kind="issue", number=8, state=State.READY, pr_number=8
            )
            merged = await insert_task(
                pool, repo=REPO, kind="issue", number=7, state=State.READY, pr_number=7
            )
            assert broken is not None and merged is not None
            maintenance = Maintenance(
                pool=pool,
                settings=settings,
                control=Control(),
                gh=Gh("engineer-token", "reviewer-token"),
            )
            await maintenance.poll_merges()
            broken_after = await get_task(pool, broken.id)
            merged_after = await get_task(pool, merged.id)
            assert broken_after is not None and broken_after.state is State.READY
            assert merged_after is not None and merged_after.state is State.DONE
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_merged_task_is_not_polled_again(
    tmp_path: Path, clean_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules("gh", [_pr_rule(7, "MERGED")])
    settings = _settings(clean_db, tmp_path)

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(
                pool, repo=REPO, kind="issue", number=1, state=State.READY, pr_number=7
            )
            assert task is not None
            maintenance = Maintenance(
                pool=pool,
                settings=settings,
                control=Control(),
                gh=Gh("engineer-token", "reviewer-token"),
            )
            await maintenance.poll_merges()
            calls = len(tools.calls("gh"))
            await maintenance.poll_merges()
            assert len(tools.calls("gh")) == calls
            updated = await get_task(pool, task.id)
            assert updated is not None and updated.state is State.DONE
        finally:
            await pool.close()

    asyncio.run(scenario())
