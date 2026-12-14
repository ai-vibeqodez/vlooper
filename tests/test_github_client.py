import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.fakes import FakeTools
from vlooper.github.client import Gh, GhAuthError, GhRateLimitError, TokenRole


def test_token_selection_and_filtered_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    monkeypatch.setenv("TG_BOT_TOKEN", "telegram-secret")
    tools.set_rules(
        "gh",
        [
            {"args": ["repo", "view"], "stdout": {"name": "demo"}},
            {"args": ["pr", "list"], "stdout": ""},
        ],
    )
    gh = Gh("engineer-token", "reviewer-token")

    async def scenario() -> None:
        assert await gh.run_json(["repo", "view", "demo", "--json", "name"]) == {"name": "demo"}
        await gh.run(["pr", "list", "--repo", "ai-warevo/demo"], role=TokenRole.REVIEWER)

    asyncio.run(scenario())
    calls = tools.calls("gh")
    assert calls[0]["token"] == "engineer-token"
    assert calls[1]["token"] == "reviewer-token"
    assert "TG_BOT_TOKEN" not in calls[0]["env"]
    assert "PATH" in calls[0]["env"]


def test_missing_token_raises_without_running(tmp_path: Path) -> None:
    gh = Gh("", "reviewer-token")
    with pytest.raises(GhAuthError):
        asyncio.run(gh.run(["repo", "view", "demo"]))


def test_rate_limit_reports_reset(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules(
        "gh",
        [
            {
                "args": ["issue", "list"],
                "code": 1,
                "stderr": "GraphQL: API rate limit already exceeded",
            },
            {"args": ["api", "rate_limit"], "stdout": "1700000000\n"},
        ],
    )
    gh = Gh("engineer-token", "reviewer-token")
    with pytest.raises(GhRateLimitError) as excinfo:
        asyncio.run(gh.run(["issue", "list", "--repo", "ai-warevo/demo"]))
    assert excinfo.value.reset_at == datetime.fromtimestamp(1700000000, UTC)


def test_authentication_error_mapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules(
        "gh",
        [{"args": ["issue", "list"], "code": 1, "stderr": "HTTP 401: Bad credentials"}],
    )
    gh = Gh("bad-token", "reviewer-token")
    with pytest.raises(GhAuthError):
        asyncio.run(gh.run(["issue", "list"]))
