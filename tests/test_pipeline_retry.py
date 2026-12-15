import asyncio
from pathlib import Path

import pytest

from tests.pipeline_support import (
    BRANCH,
    REPO,
    _comment_bodies,
    _events,
    _pipeline,
    _rules,
    _settings,
    _tool,
    init_git_repos,
    review_events,
)
from vlooper.db import create_pool, insert_task
from vlooper.models import State


def test_retry_refreshes_existing_issue_pr_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")
    tools.set_rules(
        "gh",
        [
            {
                "args": ["pr", "list"],
                "stdout": [
                    {
                        "number": 7,
                        "url": "https://github.com/ai-warevo/demo/pull/7",
                        "state": "OPEN",
                        "isDraft": True,
                        "headRefName": BRANCH,
                        "headRepositoryOwner": {"login": "ai-vibeqodez"},
                    }
                ],
            },
            *_rules(),
        ],
    )

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(
                pool,
                repo=REPO,
                kind="issue",
                number=1,
                branch=BRANCH,
                pr_number=7,
            )
            assert task is not None
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Implemented after the crash."),
                    review_events(),
                ],
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
        finally:
            await pool.close()

    asyncio.run(scenario())
    calls = tools.calls("gh")
    assert all(call["argv"][:2] != ["pr", "create"] for call in calls)
    edit = next(call["argv"] for call in calls if call["argv"][:2] == ["api", "--method"])
    body = next(arg for arg in edit if arg.startswith("body=")).removeprefix("body=")
    assert "Implemented after the crash." in body
    assert "passed locally" in body
    assert "Work in progress" not in body
    issue_comments = _comment_bodies(tools, ["issue", "comment"])
    assert all("Opened draft PR" not in text for text in issue_comments)
