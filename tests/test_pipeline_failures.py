import asyncio
from pathlib import Path

import pytest

from tests.opencode_support import step_start, text_event
from tests.pipeline_support import (
    BRANCH,
    REPO,
    _comment_bodies,
    _events,
    _pipeline,
    _settings,
    _tool,
    init_git_repos,
    review_events,
    run_git,
)
from vlooper.db import create_pool, get_task, insert_task, start_run
from vlooper.models import State


def test_guard_trip_pushes_wip_and_opens_draft_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch, pr_comment=True)
    settings = _settings(clean_db, tmp_path, max_steps=2)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo=REPO, kind="issue", number=1)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                events=[step_start(), step_start(), text_event("Still working.")],
                write_after=1,
            )
            final = await pipeline.run(task.id)
            assert final.state is State.STOPPED
            assert final.last_error == "steps"
            assert final.pr_number == 7
            assert final.fix_rounds == 0

            run_row = await pool.fetchrow("SELECT * FROM runs ORDER BY id")
            assert run_row is not None
            assert run_row["outcome"] == "interrupted"
            assert run_row["reason"] == "steps"
        finally:
            await pool.close()

    asyncio.run(scenario())
    create = next(
        call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["pr", "create"]
    )
    body = create[create.index("--body") + 1]
    assert "Work in progress" in body
    assert "`steps`" in body
    assert len(_comment_bodies(tools, ["pr", "comment"])) == 1
    assert (
        run_git(["log", "-1", "--format=%s"], settings.workspace_dir / "demo--issue1")
        == "wip: steps"
    )


def test_missing_agent_binary_stops_with_agent_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo=REPO, kind="issue", number=1)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                events=[],
                binary=tmp_path / "missing-opencode",
            )
            final = await pipeline.run(task.id)
            assert final.state is State.STOPPED
            assert final.last_error == "agent_error"
            assert final.pr_number is None
            run_row = await pool.fetchrow("SELECT * FROM runs ORDER BY id")
            assert run_row is not None
            assert run_row["outcome"] == "failed"
            assert run_row["reason"] == "agent_error"
        finally:
            await pool.close()

    asyncio.run(scenario())
    issue_comments = _comment_bodies(tools, ["issue", "comment"])
    assert any("agent_error" in text for text in issue_comments)
    assert all(call["argv"][:2] != ["pr", "create"] for call in tools.calls("gh"))


def test_crash_recovery_stops_task_and_pushes_wip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    workspace = settings.workspace_dir / "demo--issue1"
    _, fork = init_git_repos(tmp_path, workspace)
    run_git(["checkout", "-b", BRANCH], workspace)
    (workspace / "partial.txt").write_text("partial\n", encoding="utf-8")

    async def scenario() -> int:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(
                pool,
                repo=REPO,
                kind="issue",
                number=1,
                state=State.IMPLEMENTING,
                branch=BRANCH,
            )
            assert task is not None
            await start_run(
                pool,
                task.id,
                role="implement",
                model="deepseek/deepseek-flash#high",
                session_id="ses_recovered",
                prompt_hash="hash",
            )
            pipeline = _pipeline(pool, settings, tmp_path, events=_events("never used"))
            recovered = await pipeline.recover()
            assert len(recovered) == 1
            assert recovered[0].state is State.STOPPED
            assert recovered[0].last_error == "crash"
            assert recovered[0].pr_number == 7
            assert await pipeline.recover() == []

            task_row = await pool.fetchrow("SELECT * FROM tasks WHERE id = $1", task.id)
            assert task_row is not None and task_row["state"] == "STOPPED"
            run_row = await pool.fetchrow("SELECT * FROM runs ORDER BY id")
            assert run_row is not None
            assert run_row["outcome"] == "interrupted"
            assert run_row["reason"] == "crash"
            return int(task.id)
        finally:
            await pool.close()

    asyncio.run(scenario())
    assert run_git(["rev-parse", "--verify", f"refs/heads/{BRANCH}"], fork)
    assert run_git(["log", "-1", "--format=%s"], workspace) == "wip: crash"


ERROR_402: dict[str, object] = {
    "type": "error",
    "error": {"type": "provider", "message": "402 Payment Required"},
}
ERROR_429: dict[str, object] = {
    "type": "error",
    "error": {"type": "api_error", "message": "429 Too Many Requests"},
}


def test_billing_error_stops_and_blocks_intake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")
    blocked: list[str] = []
    alerts: list[tuple[str, str]] = []

    async def alert(kind: str, text: str) -> None:
        alerts.append((kind, text))

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo=REPO, kind="issue", number=1)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[[step_start(), ERROR_402]],
                exit_codes=(1,),
                alert=alert,
                block=blocked.append,
            )
            final = await pipeline.run(task.id)
            assert final.state is State.STOPPED
            assert final.last_error == "billing"
            rows = await pool.fetch("SELECT * FROM runs ORDER BY id")
            assert len(rows) == 1
            assert rows[0]["outcome"] == "failed"
            assert rows[0]["reason"] == "exit_1"
        finally:
            await pool.close()

    asyncio.run(scenario())
    assert blocked == ["billing"]
    assert len(alerts) == 1
    assert alerts[0][0] == "billing"


def test_rate_limited_run_is_retried_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo=REPO, kind="issue", number=1)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    [step_start(), ERROR_429],
                    _events("Implemented after the retry."),
                    review_events(),
                ],
                exit_codes=(1, 0, 0),
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
            assert final.attempts == 1
            rows = await pool.fetch("SELECT * FROM runs ORDER BY id")
            assert [row["role"] for row in rows] == ["implement", "implement", "review"]
            assert [row["outcome"] for row in rows] == ["failed", "completed", "completed"]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_persistent_rate_limit_stops_after_one_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo=REPO, kind="issue", number=1)
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[[step_start(), ERROR_429]],
                exit_codes=(1, 1),
            )
            final = await pipeline.run(task.id)
            assert final.state is State.STOPPED
            assert final.last_error == "rate_limit"
            rows = await pool.fetch("SELECT * FROM runs ORDER BY id")
            assert len(rows) == 2
            assert [row["outcome"] for row in rows] == ["failed", "failed"]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_crash_recovery_keeps_tasks_waiting_for_merge(tmp_path: Path, clean_db: str) -> None:
    settings = _settings(clean_db, tmp_path)

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            ready = await insert_task(
                pool, repo=REPO, kind="issue", number=2, state=State.READY, pr_number=8
            )
            awaiting = await insert_task(
                pool,
                repo=REPO,
                kind="issue",
                number=3,
                state=State.AWAITING_MERGE,
                pr_number=9,
            )
            assert ready is not None and awaiting is not None
            pipeline = _pipeline(pool, settings, tmp_path, events=[])
            assert await pipeline.recover() == []
            for task, state in ((ready, State.READY), (awaiting, State.AWAITING_MERGE)):
                current = await get_task(pool, task.id)
                assert current is not None and current.state is state
        finally:
            await pool.close()

    asyncio.run(scenario())
