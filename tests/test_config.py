import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from vlooper.agent.guard import GuardLimits
from vlooper.config import ReposConfig, load_repos, load_settings

_ENV_NAMES = (
    "DB_DSN",
    "GH_TOKEN_ENGINEER",
    "GH_TOKEN_REVIEWER",
    "DEEPSEEK_API_KEY",
    "TOKENPLAN_API_KEY",
    "ZAI_API_KEY",
    "TG_BOT_TOKEN",
    "TG_ALLOWED_USER_IDS",
    "TG_CHAT_ID",
    "TZ",
    "DIGEST_TIMES",
    "ORG",
    "OWNER_LOGIN",
    "BOT_LOGIN",
    "REVIEWER_LOGIN",
    "REPOS_PATH",
    "DATA_DIR",
    "MODEL_PROVIDERS_PATH",
    "MAX_MINUTES",
    "MAX_STEPS",
    "MAX_MINUTES_WITHOUT_PROGRESS",
    "MAX_STEPS_WITHOUT_PROGRESS",
    "MAX_REPEATED_TOOL_INPUT",
    "MAX_TOKENS",
    "MAX_SAME_FAILURE",
    "WORKSPACE_DIR",
    "MAX_FIX_ROUNDS",
    "MAX_REVIEW_ROUNDS",
    "CHECK_TIMEOUT",
    "POLL_INTERVAL",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _set_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_DSN", "postgresql://u:p@localhost:5432/vlooper_db")
    monkeypatch.setenv("GH_TOKEN_ENGINEER", "engineer-test-token")
    monkeypatch.setenv("GH_TOKEN_REVIEWER", "reviewer-test-token")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-key")
    monkeypatch.setenv("TG_BOT_TOKEN", "telegram-test-token")
    monkeypatch.setenv("TG_ALLOWED_USER_IDS", "123,456")
    monkeypatch.setenv("TG_CHAT_ID", "123")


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
    assert settings.data_dir == Path("/data")
    assert settings.model_providers_path == Path("/etc/vlooper/providers.yaml")
    assert settings.max_minutes == 90
    assert settings.max_steps == 60
    assert settings.max_minutes_without_progress == 20
    assert settings.max_steps_without_progress == 25
    assert settings.max_repeated_tool_input == 3
    assert settings.max_tokens == 3_000_000
    assert settings.max_same_failure == 2
    assert settings.max_fix_rounds == 3
    assert settings.max_review_rounds == 3
    assert settings.check_timeout == 900
    assert settings.poll_interval == 60
    assert settings.allowed_telegram_ids == {123, 456}
    assert settings.tg_chat_id == 123
    assert settings.tz == "Asia/Krasnoyarsk"
    assert [item.strftime("%H:%M") for item in settings.digest_time_objects] == [
        "09:00",
        "21:00",
    ]
    assert settings.workspace_dir == Path("/data/workspaces")
    assert GuardLimits.from_settings(settings) == GuardLimits()
    assert settings.author_whitelist == {"loktionov129", "ai-vibeqodez", "senior-architect"}
    assert "engineer-test-token" not in repr(settings)


def test_static_opencode_config_keeps_permissions_and_agent_model() -> None:
    path = Path(__file__).resolve().parents[1] / "deploy" / "opencode.json"
    config = json.loads(path.read_text(encoding="utf-8"))
    assert "providers" not in config
    assert config["permissions"] == [
        {"action": "external_directory", "resource": "*", "effect": "deny"}
    ]
    assert config["agent"]["vlooper"]["model"] == "{env:MODEL_DEFAULT}"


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


@pytest.mark.parametrize("name", ["TG_BOT_TOKEN", "TG_ALLOWED_USER_IDS", "TG_CHAT_ID"])
def test_missing_telegram_setting_fails(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _set_required(monkeypatch)
    monkeypatch.delenv(name)
    with pytest.raises(ValidationError):
        load_settings()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TG_BOT_TOKEN", ""),
        ("TG_ALLOWED_USER_IDS", ""),
        ("TG_ALLOWED_USER_IDS", "owner"),
        ("TZ", "Nowhere/Nothing"),
        ("DIGEST_TIMES", "25:00"),
    ],
)
def test_invalid_telegram_settings_fail(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    _set_required(monkeypatch)
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        load_settings()
