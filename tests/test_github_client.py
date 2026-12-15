import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.fakes import FakeTools
from vlooper.github.client import (
    Gh,
    GhAuthError,
    GhError,
    GhNotFoundError,
    GhRateLimitError,
    TokenRole,
    is_transient_error,
    rate_limit_delay,
)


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


def test_rate_limit_delay_waits_for_reset() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert rate_limit_delay(None, fallback=60, now=now) == 60
    assert rate_limit_delay(now + timedelta(seconds=30), fallback=60, now=now) == 30
    assert rate_limit_delay(now - timedelta(seconds=5), fallback=60, now=now) == 1.0


def test_transient_error_detection() -> None:
    assert is_transient_error(GhError("GraphQL: Something went wrong while executing your query"))
    assert is_transient_error(GhError("HTTP 503: Service Unavailable"))
    assert is_transient_error(GhError("gh pr list timed out after 120s"))
    assert not is_transient_error(GhAuthError("HTTP 401: Bad credentials"))
    assert not is_transient_error(GhNotFoundError("HTTP 404: Not Found"))
    assert not is_transient_error(GhRateLimitError("API rate limit already exceeded"))


def test_read_retries_transient_graphql_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = Gh("engineer-token", "reviewer-token")
    calls = 0

    async def communicate(
        _args: Sequence[str], _env: dict[str, str], _input_text: str | None
    ) -> tuple[int, str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return 1, "", "GraphQL: Something went wrong while executing your query"
        return 0, '{"name": "demo"}', ""

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(gh, "_communicate", communicate)
    monkeypatch.setattr("vlooper.github.client.asyncio.sleep", no_sleep)
    assert asyncio.run(gh.run_json(["repo", "view", "demo"])) == {"name": "demo"}
    assert calls == 2


def test_mutation_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules(
        "gh",
        [
            {
                "args": ["issue", "create"],
                "code": 1,
                "stderr": "GraphQL: Something went wrong while executing your query",
            }
        ],
    )
    gh = Gh("engineer-token", "reviewer-token")
    with pytest.raises(GhError):
        asyncio.run(gh.run_text(["issue", "create", "--repo", "ai-warevo/demo"]))
    assert len(tools.calls("gh")) == 1
