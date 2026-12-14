import asyncio
import json
from pathlib import Path

import pytest

from tests.pipeline_support import (
    BRANCH,
    PR_BRANCH,
    REPO,
    TITLE,
    _check_outputs,
    _comment_bodies,
    _events,
    _pipeline,
    _rules,
    _settings,
    _tool,
    init_git_repos,
    review_events,
    run_git,
)
from vlooper.db import create_pool, insert_task
from vlooper.models import State, Task


def test_issue_becomes_a_draft_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    _, fork = init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")
    seen: list[State] = []

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo=REPO, kind="issue", number=1)
            assert task is not None

            async def notify(updated: Task, _note: str | None) -> None:
                seen.append(updated.state)

            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Implemented the parser fix."),
                    review_events("approve", "The parser fix looks correct."),
                ],
                notify=notify,
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
            assert final.branch == BRANCH
            assert final.pr_number == 7
            assert final.attempts == 1
            assert final.session_id is not None
            assert final.fix_rounds == 0
            assert seen[-1] is State.READY
            assert State.CHECKING in seen and State.PUSHING in seen

            run_row = await pool.fetchrow("SELECT * FROM runs ORDER BY id")
            assert run_row is not None
            assert run_row["role"] == "implement"
            assert run_row["outcome"] == "completed"
            assert run_row["reason"] is None
            assert run_row["check_output"] == "checks passed"
            assert run_row["tokens_input"] == 10
            assert run_row["tokens_output"] == 5
            assert run_row["cost_usd"] > 0
            assert run_row["log_path"]
            runs = await pool.fetch("SELECT * FROM runs ORDER BY id")
            assert [row["role"] for row in runs] == ["implement", "review"]
            assert runs[1]["model"] == "deepseek/deepseek-v4-pro#high"
            assert runs[1]["outcome"] == "completed"
        finally:
            await pool.close()

    asyncio.run(scenario())
    assert run_git(["rev-parse", "--verify", f"refs/heads/{BRANCH}"], fork)
    assert run_git(["log", "-1", "--format=%s"], settings.workspace_dir / "demo--issue1") == (
        "vlooper: Fix the parser"
    )
    create = next(
        call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["pr", "create"]
    )
    body = create[create.index("--body") + 1]
    assert "Closes #1" in body
    assert "Implemented the parser fix." in body
    assert "`./test.sh` passed locally" in body
    assert "## Assumptions" in body
    assert "--draft" in create
    issue_comments = _comment_bodies(tools, ["issue", "comment"])
    assert any("started work" in text for text in issue_comments)
    assert any("Opened draft PR #7" in text for text in issue_comments)
    review_call = next(call for call in tools.calls("gh") if call["argv"][:2] == ["pr", "review"])
    assert review_call["token"] == "reviewer-test-token"
    assert "--approve" in review_call["argv"]
    ready_call = next(call for call in tools.calls("gh") if call["argv"][:2] == ["pr", "ready"])
    assert ready_call["token"] == "engineer-test-token"


def test_no_checks_still_opens_a_draft_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1", with_test_script=False)
    notes: list[str | None] = []

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo=REPO, kind="issue", number=1)
            assert task is not None

            async def notify(_task: Task, note: str | None) -> None:
                notes.append(note)

            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Implemented without a test suite."),
                    review_events(),
                ],
                notify=notify,
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
            assert final.pr_number == 7
            run_row = await pool.fetchrow("SELECT * FROM runs ORDER BY id")
            assert run_row is not None
            assert run_row["check_output"] is None
        finally:
            await pool.close()

    asyncio.run(scenario())
    assert "no automated checks found" in notes
    create = next(
        call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["pr", "create"]
    )
    assert "No automated checks were found" in create[create.index("--body") + 1]


def test_existing_pr_task_reuses_its_branch_and_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    tools.set_rules(
        "gh",
        [
            *_rules(pr_comment=True),
            {
                "args": ["pr", "view", "7"],
                "stdout": {
                    "title": TITLE,
                    "body": "Please finish this pull request.",
                    "headRefName": PR_BRANCH,
                    "baseRefName": "main",
                },
            },
        ],
    )
    settings = _settings(clean_db, tmp_path)
    workspace = settings.workspace_dir / "demo--pr7"
    init_git_repos(tmp_path, workspace)
    run_git(["checkout", "-b", PR_BRANCH], workspace)

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(
                pool,
                repo=REPO,
                kind="pr",
                number=7,
                branch=PR_BRANCH,
                pr_number=7,
            )
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Finished the pull request."),
                    review_events(),
                ],
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
            assert final.pr_number == 7
            assert final.branch == PR_BRANCH
        finally:
            await pool.close()

    asyncio.run(scenario())
    assert all(call["argv"][:2] != ["pr", "create"] for call in tools.calls("gh"))
    assert any("started work" in text for text in _comment_bodies(tools, ["pr", "comment"]))


def test_failing_check_triggers_one_fix_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")
    seen: list[State] = []

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo=REPO, kind="issue", number=1)
            assert task is not None

            async def notify(updated: Task, _note: str | None) -> None:
                seen.append(updated.state)

            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Completed after the check failed."),
                    _events("Completed after the check failed."),
                    review_events(),
                ],
                write_after=1,
                notify=notify,
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
            assert final.fix_rounds == 1
            assert final.attempts == 2
            assert seen.count(State.FIXING) == 1

            rows = await pool.fetch("SELECT * FROM runs ORDER BY id")
            assert [row["role"] for row in rows] == ["implement", "fix", "review"]
            assert [row["outcome"] for row in rows] == ["completed", "completed", "completed"]
            assert _check_outputs(list(rows[:2])) == ["done.txt missing", "checks passed"]
        finally:
            await pool.close()

    asyncio.run(scenario())
    invocations = [
        json.loads(line)
        for line in (tmp_path / "opencode.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(invocations) == 3
    assert "did not pass the checks" in invocations[1][-1]
    assert "Return JSON only" in invocations[2][-1]
    create = next(
        call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["pr", "create"]
    )
    assert "Completed after the check failed." in create[create.index("--body") + 1]
