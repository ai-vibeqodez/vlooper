import asyncio
import json
from pathlib import Path

import pytest

from tests.pipeline_support import (
    REPO,
    _events,
    _pipeline,
    _rules,
    _settings,
    _tool,
    init_git_repos,
    review_events,
)
from vlooper.db import create_pool, insert_task, kv_get
from vlooper.models import State, Trigger
from vlooper.pipeline.blocked import parse_blocked


def test_parse_blocked_accepts_only_a_final_marker_line() -> None:
    assert parse_blocked("I need a decision.\nVLOOPER_BLOCKED: Keep the old API?") == (
        "Keep the old API?"
    )
    assert parse_blocked("VLOOPER_BLOCKED:") is None
    assert parse_blocked("VLOOPER_BLOCKED: question\nThen I continued.") is None
    assert parse_blocked("Done.") is None


def test_blocked_implementer_waits_for_t4_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = _tool(tmp_path, monkeypatch)
    tools.set_rules(
        "gh",
        [
            *_rules(),
            {
                "args": ["api", "repos/ai-warevo/demo/issues/1/comments"],
                "stdout": [{"id": 301, "user": {"login": "loktionov129"}}],
            },
        ],
    )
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
                    _events("I need a decision.\nVLOOPER_BLOCKED: Keep the old API?"),
                    _events("Kept the old API."),
                    review_events("approve", "Looks good."),
                ],
                write_after=1,
            )
            blocked = await pipeline.run(task.id)
            assert blocked.state is State.BLOCKED
            assert blocked.last_error == "Keep the old API?"
            assert blocked.pr_number is None
            seen = await pool.fetch(
                "SELECT comment_id FROM seen_comments WHERE task_id = $1", task.id
            )
            assert {row["comment_id"] for row in seen} == {301}

            answer = Trigger(
                source="T4",
                repo=REPO,
                kind="issue",
                number=1,
                task_id=task.id,
                author="loktionov129",
                comment_id=302,
                body="Keep the old API and the tests.",
            )
            final = await pipeline.run(task.id, triggers=[answer])
            assert final.state is State.READY
            assert final.last_error is None
            assert final.pr_number == 7
            assert await kv_get(pool, f"hint:{task.id}") is None
        finally:
            await pool.close()

    asyncio.run(scenario())
    invocations = [
        json.loads(line)
        for line in (tmp_path / "opencode.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert "Prompt template: implement v4" in invocations[0][-1]
    assert "VLOOPER_BLOCKED: <question>" in invocations[0][-1]
    assert "Keep the old API and the tests." in invocations[1][-1]
    assert "Keep the old API and the tests." in invocations[2][-1]
    assert "authoritative for any question the issue left open" in invocations[2][-1]
    comments = [
        call["argv"][call["argv"].index("--body") + 1]
        for call in tools.calls("gh")
        if call["argv"][:2] == ["issue", "comment"]
    ]
    assert any("Keep the old API?" in body for body in comments)
