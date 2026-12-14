import asyncio
import json
from pathlib import Path

import pytest

from tests.opencode_support import step_start, text_event
from tests.pipeline_support import (
    _events,
    _pipeline,
    _settings,
    _tool,
    init_git_repos,
    review_events,
    run_git,
)
from vlooper.db import create_pool, insert_task
from vlooper.models import State, Task


def test_review_changes_then_fix_then_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")
    seen: list[State] = []

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None

            async def notify(updated: Task, _note: str | None) -> None:
                seen.append(updated.state)

            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Implemented the parser fix."),
                    review_events(
                        "request_changes",
                        "The fix is incomplete.",
                        blocking=("Add the missing regression test.",),
                    ),
                    _events("Added the regression test."),
                    review_events("approve", "The regression test covers the fix."),
                ],
                notify=notify,
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
            assert final.review_rounds == 1
            assert final.attempts == 2
            assert final.fix_rounds == 0
            rows = await pool.fetch("SELECT * FROM runs ORDER BY id")
            assert [row["role"] for row in rows] == ["implement", "review", "fix", "review"]
            assert seen.count(State.REVIEWING) == 2
            assert seen.count(State.FIXING_REVIEW) == 1
            assert seen[-1] is State.READY
        finally:
            await pool.close()

    asyncio.run(scenario())
    reviews = [call for call in tools.calls("gh") if call["argv"][:2] == ["pr", "review"]]
    assert len(reviews) == 2
    assert reviews[0]["token"] == "reviewer-test-token"
    assert "--request-changes" in reviews[0]["argv"]
    assert "--approve" in reviews[1]["argv"]
    first_body = reviews[0]["argv"][reviews[0]["argv"].index("--body") + 1]
    assert "Add the missing regression test." in first_body
    ready = [call for call in tools.calls("gh") if call["argv"][:2] == ["pr", "ready"]]
    assert len(ready) == 1
    invocations = [
        json.loads(line)
        for line in (tmp_path / "opencode.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(invocations) == 4
    assert "Add the missing regression test." in invocations[2][-1]
    assert "review-fix v1" in invocations[2][-1]
    ahead = run_git(
        ["rev-list", "--count", "upstream/main..HEAD"],
        settings.workspace_dir / "demo--issue1",
    )
    assert ahead == "1"


def test_malformed_review_is_reasked_once_then_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Implemented the parser fix."),
                    _events("not json at all"),
                    _events("still not json"),
                    _events("Addressed the reviewer's raw feedback."),
                    review_events(),
                ],
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
            assert final.review_rounds == 1
            rows = await pool.fetch("SELECT * FROM runs ORDER BY id")
            assert [row["role"] for row in rows] == [
                "implement",
                "review",
                "review",
                "fix",
                "review",
            ]
            assert rows[1]["session_id"] == rows[2]["session_id"]
            assert rows[1]["session_id"] != rows[4]["session_id"]
            assert rows[1]["outcome"] == "completed"
            assert rows[2]["outcome"] == "completed"
        finally:
            await pool.close()

    asyncio.run(scenario())
    reviews = [call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["pr", "review"]]
    assert len(reviews) == 2
    assert "--request-changes" in reviews[0]
    assert "still not json" in reviews[0][reviews[0].index("--body") + 1]
    assert "--approve" in reviews[1]
    invocations = [
        json.loads(line)
        for line in (tmp_path / "opencode.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert "not valid JSON" in invocations[2][-1]
    assert "still not json" in invocations[3][-1]


def test_review_round_cap_stops_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch, pr_comment=True)
    settings = _settings(clean_db, tmp_path, max_review_rounds=1)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Implemented the parser fix."),
                    review_events("request_changes", "Still incomplete.", blocking=("Fix it.",)),
                    _events("Tried again."),
                    review_events(
                        "request_changes",
                        "Still incomplete.",
                        blocking=("Fix it.",),
                    ),
                ],
            )
            final = await pipeline.run(task.id)
            assert final.state is State.STOPPED
            assert final.last_error == "review_rounds"
            assert final.review_rounds == 1
            assert final.attempts == 2
        finally:
            await pool.close()

    asyncio.run(scenario())
    reviews = [call for call in tools.calls("gh") if call["argv"][:2] == ["pr", "review"]]
    assert len(reviews) == 2
    assert all("--request-changes" in call["argv"] for call in reviews)
    ready = [call for call in tools.calls("gh") if call["argv"][:2] == ["pr", "ready"]]
    assert ready == []
    comments = [call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["pr", "comment"]]
    assert any("review_rounds" in argv[argv.index("--body") + 1] for argv in comments)


def test_reviewer_dirty_workspace_is_discarded_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    workspace = settings.workspace_dir / "demo--issue1"
    init_git_repos(tmp_path, workspace)

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Implemented the parser fix."),
                    review_events("approve", "Looks good."),
                ],
                dirty_calls=(2,),
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
            review_row = await pool.fetchrow(
                "SELECT * FROM runs WHERE role = 'review' ORDER BY id DESC LIMIT 1"
            )
            assert review_row is not None
            assert review_row["outcome"] == "completed"
            assert review_row["reason"] == "reviewer_violation"
        finally:
            await pool.close()

    asyncio.run(scenario())
    assert not (workspace / "reviewer_dirt.txt").exists()
    assert run_git(["status", "--porcelain"], workspace) == ""


def test_guard_trip_during_review_stops_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch, pr_comment=True)
    settings = _settings(clean_db, tmp_path, max_steps=2)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Implemented the parser fix."),
                    [step_start(), step_start(), text_event("Reviewing.")],
                ],
            )
            final = await pipeline.run(task.id)
            assert final.state is State.STOPPED
            assert final.last_error == "steps"
            review_row = await pool.fetchrow(
                "SELECT * FROM runs WHERE role = 'review' ORDER BY id DESC LIMIT 1"
            )
            assert review_row is not None
            assert review_row["outcome"] == "interrupted"
            assert review_row["reason"] == "steps"
        finally:
            await pool.close()

    asyncio.run(scenario())
    reviews = [call for call in tools.calls("gh") if call["argv"][:2] == ["pr", "review"]]
    assert reviews == []
