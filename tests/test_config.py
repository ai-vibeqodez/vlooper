from pathlib import Path

import pytest
from pydantic import ValidationError

from vlooper.config import ReposConfig, load_repos, load_settings

_ENV_NAMES = (
    "DB_DSN",
    "GH_TOKEN_ENGINEER",
    "GH_TOKEN_REVIEWER",
    "ORG",
    "OWNER_LOGIN",
    "BOT_LOGIN",
    "REVIEWER_LOGIN",
    "REPOS_PATH",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _set_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_DSN", "postgresql://u:p@localhost:5432/vlooper_db")
    monkeypatch.setenv("GH_TOKEN_ENGINEER", "engineer-test-token")
    monkeypatch.setenv("GH_TOKEN_REVIEWER", "reviewer-test-token")


def test_missing_db_dsn_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    monkeypatch.delenv("DB_DSN")
    with pytest.raises(ValidationError):
        load_settings()


def test_empty_db_dsn_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    monkeypatch.setenv("DB_DSN", "")
    with pytest.raises(ValidationError):
        load_settings()


def test_missing_github_token_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    monkeypatch.delenv("GH_TOKEN_REVIEWER")
    with pytest.raises(ValidationError):
        load_settings()


def test_defaults_and_whitelist(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_required(monkeypatch)
    settings = load_settings()
    assert settings.http_port == 8090
    assert settings.log_level == "INFO"
    assert settings.org == "ai-warevo"
    assert settings.author_whitelist == {"loktionov129", "ai-vibeqodez", "senior-architect"}
    assert "engineer-test-token" not in repr(settings)


def test_repos_config_loaded(tmp_path: Path) -> None:
    path = tmp_path / "repos.yaml"
    path.write_text(
        "org: ai-warevo\nexclude: [vpsqa, .github]\noverrides:\n"
        "  demo:\n    default_branch: main\n    check_timeout: 1200\n",
        encoding="utf-8",
    )
    repos = load_repos(path, expected_org="ai-warevo")
    assert isinstance(repos, ReposConfig)
    assert repos.is_excluded("vpsqa")
    assert not repos.is_excluded("vlooper")
    assert repos.overrides["demo"].default_branch == "main"
    with pytest.raises(ValueError, match="does not match"):
        load_repos(path, expected_org="other-org")
