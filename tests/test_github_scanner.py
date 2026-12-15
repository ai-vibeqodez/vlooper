import asyncio
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from tests.fakes import FakeTools
from vlooper.config import ReposConfig
from vlooper.db import create_pool, insert_task
from vlooper.github.client import Gh
from vlooper.github.scanner import Scanner
from vlooper.models import State

_ISSUES = {"args": ["api", "repos/ai-warevo/demo/issues?"], "stdout": []}
_PULLS = {"args": ["api", "repos/ai-warevo/demo/pulls?"], "stdout": []}
_REPOS = {
    "args": ["repo", "list"],
    "stdout": [
        {"name": "demo", "isArchived": False},
        {"name": "vpsqa", "isArchived": False},
    ],
}


def _scanner(pool: asyncpg.Pool, gh: Gh) -> Scanner:
    repos = ReposConfig(org="ai-warevo", exclude=["vpsqa", ".github"])
    return Scanner(
        pool,
        gh,
        repos,
        whitelist=frozenset({"loktionov129", "ai-vibeqodez", "senior-architect"}),
        bot_login="ai-vibeqodez",
    )


def _issue(
    number: int,
    author: str,
    assignees: tuple[str, ...] = (),
    labels: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "number": number,
        "user": {"login": author},
        "assignees": [{"login": login} for login in assignees],
        "labels": [{"name": label} for label in labels],
        "locked": False,
        "state": "open",
    }


def test_t1_issues_are_deduplicated_and_filtered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    issues = [
        _issue(1, "loktionov129", ("ai-vibeqodez",)),
        _issue(2, "stranger", ("ai-vibeqodez",)),
        _issue(3, "loktionov129", ("ai-vibeqodez",), ("vlooper:skip",)),
        _issue(4, "ai-vibeqodez"),
        _issue(5, "loktionov129"),
    ]
    tools.set_rules("gh", [_REPOS, {**_ISSUES, "stdout": issues}, _PULLS])
    gh = Gh("engineer-token", "reviewer-token")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            scanner = _scanner(pool, gh)
            triggers = await scanner.scan()
            assert [(t.source, t.number) for t in triggers] == [("T1", 1), ("T1", 4)]
            assert triggers[0].task_id > 0
            assert await pool.fetchval("SELECT count(*) FROM tasks") == 2
            assert await scanner.scan() == []
        finally:
            await pool.close()

    asyncio.run(scenario())
    issue_queries = [
        call["argv"][1]
        for call in tools.calls("gh")
        if call["argv"][0] == "api" and call["argv"][1].startswith("repos/ai-warevo/demo/issues?")
    ]
    assert any("assignee=ai-vibeqodez" in query for query in issue_queries)
    assert any("creator=ai-vibeqodez" in query for query in issue_queries)


def test_t3_pr_task_created_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    pr = {
        "number": 5,
        "user": {"login": "loktionov129"},
        "assignees": [{"login": "ai-vibeqodez"}],
        "labels": [],
        "locked": False,
        "head": {
            "ref": "vlooper/5-fix",
            "repo": {"name": "demo", "owner": {"login": "ai-vibeqodez"}},
        },
    }
    empty_feedback = [
        {"args": ["api", "repos/ai-warevo/demo/pulls/5/reviews?"], "stdout": []},
        {"args": ["api", "repos/ai-warevo/demo/pulls/5/comments?"], "stdout": []},
        {"args": ["api", "repos/ai-warevo/demo/issues/5/comments?"], "stdout": []},
    ]
    tools.set_rules("gh", [_REPOS, _ISSUES, {**_PULLS, "stdout": [pr]}, *empty_feedback])
    gh = Gh("engineer-token", "reviewer-token")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            scanner = _scanner(pool, gh)
            triggers = await scanner.scan()
            assert [(t.source, t.number) for t in triggers] == [("T3", 5)]
            row = await pool.fetchrow("SELECT kind, branch, pr_number FROM tasks")
            assert row is not None and row["kind"] == "pr"
            assert row["branch"] == "vlooper/5-fix" and row["pr_number"] == 5
            assert await scanner.scan() == []
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_foreign_head_pr_is_skipped_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    pr = {
        "number": 6,
        "user": {"login": "loktionov129"},
        "assignees": [{"login": "ai-vibeqodez"}],
        "labels": [],
        "locked": False,
        "head": {
            "ref": "feature/x",
            "repo": {"name": "demo", "owner": {"login": "someone-else"}},
        },
    }
    tools.set_rules(
        "gh",
        [
            _REPOS,
            _ISSUES,
            {**_PULLS, "stdout": [pr]},
            {"args": ["pr", "comment"], "stdout": ""},
        ],
    )
    gh = Gh("engineer-token", "reviewer-token")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            scanner = _scanner(pool, gh)
            assert await scanner.scan() == []
            row = await pool.fetchrow("SELECT state FROM tasks WHERE number = 6")
            assert row is not None and row["state"] == "SKIPPED"
            assert await scanner.scan() == []
        finally:
            await pool.close()

    asyncio.run(scenario())
    comment_calls = [c for c in tools.calls("gh") if c["argv"][:2] == ["pr", "comment"]]
    assert len(comment_calls) == 1


def test_t2_feedback_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    pr = {
        "number": 5,
        "user": {"login": "loktionov129"},
        "assignees": [],
        "labels": [],
        "locked": False,
        "head": {
            "ref": "vlooper/5-fix",
            "repo": {"name": "demo", "owner": {"login": "ai-vibeqodez"}},
        },
    }
    rules: list[dict[str, Any]] = [
        _REPOS,
        _ISSUES,
        {**_PULLS, "stdout": [pr]},
        {
            "args": ["api", "repos/ai-warevo/demo/pulls/5/reviews?"],
            "stdout": [
                {
                    "id": 101,
                    "user": {"login": "loktionov129"},
                    "state": "CHANGES_REQUESTED",
                    "body": "rename x",
                },
                {
                    "id": 102,
                    "user": {"login": "ai-vibeqodez"},
                    "state": "COMMENTED",
                    "body": "bot",
                },
                {
                    "id": 105,
                    "user": {"login": "loktionov129"},
                    "state": "APPROVED",
                    "body": "looks good",
                },
                {
                    "id": 106,
                    "user": {"login": "loktionov129"},
                    "state": "DISMISSED",
                    "body": "old",
                },
            ],
        },
        {
            "args": ["api", "repos/ai-warevo/demo/pulls/5/comments?"],
            "stdout": [{"id": 103, "user": {"login": "senior-architect"}, "body": "nit"}],
        },
        {
            "args": ["api", "repos/ai-warevo/demo/issues/5/comments?"],
            "stdout": [{"id": 104, "user": {"login": "stranger"}, "body": "ignore"}],
        },
    ]
    tools.set_rules("gh", rules)
    gh = Gh("engineer-token", "reviewer-token")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            await insert_task(
                pool, repo="demo", kind="pr", number=5, branch="vlooper/5-fix", pr_number=5
            )
            scanner = _scanner(pool, gh)
            triggers = await scanner.scan()
            assert [(t.source, t.comment_id) for t in triggers] == [
                ("T2", 101),
                ("T2", 103),
            ]
            assert triggers[0].review_state == "CHANGES_REQUESTED"
            for trigger in triggers:
                await scanner.mark_seen(trigger)
            assert await scanner.scan() == []
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_t4_waits_for_blocked_issue_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules(
        "gh",
        [
            _REPOS,
            _ISSUES,
            _PULLS,
            {
                "args": ["api", "repos/ai-warevo/demo/issues/1/comments?"],
                "stdout": [
                    {"id": 201, "user": {"login": "loktionov129"}, "body": "answer"},
                    {"id": 202, "user": {"login": "ai-vibeqodez"}, "body": "bot"},
                    {"id": 203, "user": {"login": "stranger"}, "body": "nope"},
                ],
            },
        ],
    )
    gh = Gh("engineer-token", "reviewer-token")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            await insert_task(pool, repo="demo", kind="issue", number=1, state=State.BLOCKED)
            scanner = _scanner(pool, gh)
            triggers = await scanner.scan()
            assert [(t.source, t.comment_id, t.task_id) for t in triggers] == [("T4", 201, 1)]
            await scanner.mark_seen(triggers[0])
            assert await scanner.scan() == []
        finally:
            await pool.close()

    asyncio.run(scenario())
