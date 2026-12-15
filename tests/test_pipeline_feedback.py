import asyncio
import json
from pathlib import Path

import pytest

from tests.pipeline_support import (
    PR_BRANCH,
    REPO,
    _events,
    _pipeline,
    _settings,
    _tool,
    init_git_repos,
    review_events,
    run_git,
)
from vlooper.config import Settings
from vlooper.db import create_pool, get_task, insert_task, kv_get
from vlooper.models import State, Trigger


def _ready_branch(tmp_path: Path, settings: Settings) -> None:
    workspace = settings.workspace_dir / "demo--issue1"
    init_git_repos(tmp_path, workspace)
    run_git(["checkout", "-b", PR_BRANCH], workspace)
    (workspace / "change.txt").write_text("change\n", encoding="utf-8")
    run_git(["add", "-A"], workspace)
    run_git(
        [
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "prior change",
        ],
        workspace,
    )


def test_owner_feedback_runs_fix_then_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    _ready_branch(tmp_path, settings)

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(
                pool,
                repo=REPO,
                kind="issue",
                number=1,
                state=State.READY,
                branch=PR_BRANCH,
                pr_number=7,
            )
            assert task is not None
            await pool.execute(
                "UPDATE tasks SET session_id = 'ses_previous' WHERE id = $1", task.id
            )
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Renamed the field."),
                    review_events("approve", "Looks good."),
                ],
                write_after=0,
            )
            trigger = Trigger(
                source="T2",
                repo=REPO,
                kind="issue",
                number=1,
                task_id=task.id,
                author="loktionov129",
                comment_id=101,
                body="Please rename x.",
                review_state="CHANGES_REQUESTED",
            )
            final = await pipeline.run(task.id, triggers=[trigger])
            assert final.state is State.READY
            assert final.session_id == "ses_previous"
            assert final.attempts == 1
            assert final.review_rounds == 0
            rows = await pool.fetch("SELECT role FROM runs ORDER BY id")
            assert [row["role"] for row in rows] == ["fix", "review"]
            seen = await pool.fetch(
                "SELECT comment_id FROM seen_comments WHERE task_id = $1", task.id
            )
            assert {row["comment_id"] for row in seen} == {501}
        finally:
            await pool.close()

    asyncio.run(scenario())
    invocations = [
        json.loads(line)
        for line in (tmp_path / "opencode.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert "Please rename x." in invocations[0][-1]
    assert "review-fix v2" in invocations[0][-1]
    assert "Please rename x." in invocations[1][-1]
    assert "authoritative for any question the issue left open" in invocations[1][-1]
    ready_calls = [
        call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["pr", "ready"]
    ]
    assert len(ready_calls) == 2
    assert "--undo" in ready_calls[0]
    assert "--undo" not in ready_calls[1]


def test_blocked_issue_answer_resumes_with_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo=REPO, kind="issue", number=1, state=State.BLOCKED)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Used the streaming parser."),
                    review_events("approve", "Looks good."),
                ],
                write_after=0,
            )
            trigger = Trigger(
                source="T4",
                repo=REPO,
                kind="issue",
                number=1,
                task_id=task.id,
                author="loktionov129",
                comment_id=201,
                body="Use the streaming parser.",
            )
            final = await pipeline.run(task.id, triggers=[trigger])
            assert final.state is State.READY
            assert await get_task(pool, task.id) is not None
            assert await kv_get(pool, f"hint:{task.id}") is None
        finally:
            await pool.close()

    asyncio.run(scenario())
    invocations = [
        json.loads(line)
        for line in (tmp_path / "opencode.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert "Use the streaming parser." in invocations[0][-1]
    assert "Prompt template: implement v4" in invocations[0][-1]
