import asyncio
import json
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import asyncpg
import pytest

from tests.fakes import FakeTools
from vlooper.github.client import Gh
from vlooper.github.pr import (
    comment_pr,
    create_draft_pr,
    pr_status,
    preflight_ci,
)
from vlooper.github.review import post_review


def test_review_posts_with_reviewer_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules("gh", [{"args": ["pr", "review"], "stdout": ""}])
    gh = Gh("engineer-token", "reviewer-token")
    asyncio.run(post_review(gh, "demo", "ai-warevo", 7, "request_changes", "please fix the tests"))
    call = tools.calls("gh")[0]
    assert call["token"] == "reviewer-token"
    assert "--request-changes" in call["argv"]
    assert "ai-warevo/demo" in call["argv"]


def test_create_draft_pr_is_reused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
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
                        "headRefName": "vlooper/1-fix",
                        "headRepositoryOwner": {"login": "ai-vibeqodez"},
                    }
                ],
            },
            {"args": ["api", "--method", "PATCH"], "stdout": ""},
        ],
    )
    gh = Gh("engineer-token", "reviewer-token")
    pr = asyncio.run(
        create_draft_pr(
            gh,
            "demo",
            "ai-warevo",
            base="main",
            branch="vlooper/1-fix",
            bot_login="ai-vibeqodez",
            title="fix",
            body="body",
        )
    )
    assert pr.number == 7
    calls = tools.calls("gh")
    assert all(call["argv"][:2] != ["pr", "create"] for call in calls)
    edit = next(call["argv"] for call in calls if call["argv"][:2] == ["api", "--method"])
    assert edit[edit.index("-f") + 1] == "title=fix"
    assert edit[edit.index("-f", edit.index("-f") + 1) + 1] == "body=body"


def test_create_draft_pr_parses_create_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules(
        "gh",
        [
            {"args": ["pr", "list"], "stdout": []},
            {
                "args": ["pr", "create"],
                "stdout": "https://github.com/ai-warevo/demo/pull/8\n",
            },
        ],
    )
    gh = Gh("engineer-token", "reviewer-token")
    pr = asyncio.run(
        create_draft_pr(
            gh,
            "demo",
            "ai-warevo",
            base="main",
            branch="vlooper/1-fix",
            bot_login="ai-vibeqodez",
            title="fix",
            body="body",
        )
    )
    assert pr.number == 8 and pr.is_draft and pr.head_owner == "ai-vibeqodez"
    create_call = next(
        call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["pr", "create"]
    )
    assert "--draft" in create_call
    assert "ai-vibeqodez:vlooper/1-fix" in create_call


def test_create_draft_pr_rechecks_after_transient_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = Gh("engineer-token", "reviewer-token")
    created = False
    create_calls = 0
    list_calls = 0

    async def communicate(
        args: Sequence[str], _env: dict[str, str], _input_text: str | None
    ) -> tuple[int, str, str]:
        nonlocal created, create_calls, list_calls
        if args[:2] == ["pr", "list"]:
            list_calls += 1
            items: list[dict[str, object]] = []
            if created:
                items = [
                    {
                        "number": 7,
                        "url": "https://github.com/ai-warevo/demo/pull/7",
                        "state": "OPEN",
                        "isDraft": True,
                        "headRefName": "vlooper/1-fix",
                        "headRepositoryOwner": {"login": "ai-vibeqodez"},
                    }
                ]
            return 0, json.dumps(items), ""
        if args[:2] == ["pr", "create"]:
            create_calls += 1
            created = True
            return 1, "", "GraphQL: Something went wrong while executing your query"
        raise AssertionError(f"unexpected gh command: {args}")

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(gh, "_communicate", communicate)
    monkeypatch.setattr("vlooper.github.client.asyncio.sleep", no_sleep)
    pr = asyncio.run(
        create_draft_pr(
            gh,
            "demo",
            "ai-warevo",
            base="main",
            branch="vlooper/1-fix",
            bot_login="ai-vibeqodez",
            title="fix",
            body="body",
        )
    )
    assert pr.number == 7
    assert create_calls == 1
    assert list_calls == 2


def test_comment_pr_uses_engineer_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules("gh", [{"args": ["pr", "comment"], "stdout": ""}])
    gh = Gh("engineer-token", "reviewer-token")
    asyncio.run(comment_pr(gh, "demo", "ai-warevo", 7, "hello"))
    assert tools.calls("gh")[0]["token"] == "engineer-token"


def test_pr_status_and_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    status = {
        "state": "OPEN",
        "mergedAt": None,
        "headRefOid": "abc123",
        "reviewDecision": "",
        "statusCheckRollup": [{"name": "ci"}],
    }
    tools.set_rules("gh", [{"args": ["pr", "view"], "stdout": status}])
    gh = Gh("engineer-token", "reviewer-token")

    class _Pool:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        async def fetchval(self, query: str, *args: object) -> object:
            return self.values.get(str(args[0]))

        async def execute(self, query: str, *args: object) -> str:
            self.values[str(args[0])] = str(args[1])
            return "INSERT 0 1"

    pool = cast(asyncpg.Pool, _Pool())

    async def scenario() -> None:
        parsed = await pr_status(gh, "demo", "ai-warevo", 7)
        assert parsed.has_checks and parsed.head_oid == "abc123" and not parsed.merged
        assert await preflight_ci(pool, gh, "demo", "ai-warevo", 7) is True
        first_count = len(tools.calls("gh"))
        assert await preflight_ci(pool, gh, "demo", "ai-warevo", 7) is True
        assert len(tools.calls("gh")) == first_count

    asyncio.run(scenario())
