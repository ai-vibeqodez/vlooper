"""Process configuration. Values come from the environment; missing required ones fail fast."""

from datetime import time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings consumed by the code that exists today; fields grow with each phase."""

    model_config = SettingsConfigDict(extra="ignore")

    db_dsn: str
    gh_token_engineer: SecretStr
    gh_token_reviewer: SecretStr
    deepseek_api_key: SecretStr
    tg_bot_token: SecretStr
    tg_allowed_user_ids: str
    tg_chat_id: int
    org: str = "ai-warevo"
    owner_login: str = "loktionov129"
    bot_login: str = "ai-vibeqodez"
    reviewer_login: str = "senior-architect"
    repos_path: Path = Path("repos.yaml")
    data_dir: Path = Path("/data")
    workspace_dir: Path = Path("/data/workspaces")
    model_default: str = Field(default="deepseek/deepseek-flash#high", min_length=1)
    model_escalated: str = Field(default="deepseek/deepseek-v4-pro#high", min_length=1)
    max_minutes: float = Field(default=90, gt=0)
    max_steps: int = Field(default=60, ge=1)
    max_minutes_without_progress: float = Field(default=20, gt=0)
    max_steps_without_progress: int = Field(default=25, ge=1)
    max_repeated_tool_input: int = Field(default=3, ge=2)
    max_tokens: int = Field(default=3_000_000, ge=1)
    max_same_failure: int = Field(default=2, ge=2)
    max_fix_rounds: int = Field(default=3, ge=0)
    max_review_rounds: int = Field(default=3, ge=0)
    check_timeout: int = Field(default=900, ge=1)
    poll_interval: int = Field(default=60, ge=1)
    tz: str = "Asia/Krasnoyarsk"
    digest_times: str = "09:00,21:00"
    http_port: int = Field(default=8090, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("db_dsn")
    @classmethod
    def _check_dsn(cls, value: str) -> str:
        if not value.startswith(("postgres://", "postgresql://")):
            raise ValueError("DB_DSN must be a postgres:// or postgresql:// URL")
        return value

    @field_validator("gh_token_engineer", "gh_token_reviewer")
    @classmethod
    def _check_token(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("GitHub tokens must not be empty")
        return value

    @field_validator("deepseek_api_key")
    @classmethod
    def _check_deepseek_key(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("DEEPSEEK_API_KEY must not be empty")
        return value

    @field_validator("tg_bot_token")
    @classmethod
    def _check_tg_token(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("TG_BOT_TOKEN must not be empty")
        return value

    @field_validator("tg_allowed_user_ids")
    @classmethod
    def _check_allowed_ids(cls, value: str) -> str:
        parts = [part.strip() for part in value.split(",") if part.strip()]
        if not parts:
            raise ValueError("TG_ALLOWED_USER_IDS must contain at least one user id")
        try:
            ids = [int(part) for part in parts]
        except ValueError as exc:
            raise ValueError("TG_ALLOWED_USER_IDS must be comma-separated integers") from exc
        if any(user_id <= 0 for user_id in ids):
            raise ValueError("Telegram user ids must be positive")
        return value

    @field_validator("tz")
    @classmethod
    def _check_tz(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("TZ must be a known IANA time zone") from exc
        return value

    @field_validator("digest_times")
    @classmethod
    def _check_digest_times(cls, value: str) -> str:
        _parse_digest_times(value)
        return value

    @property
    def author_whitelist(self) -> frozenset[str]:
        return frozenset({self.owner_login, self.bot_login, self.reviewer_login})

    @property
    def allowed_telegram_ids(self) -> frozenset[int]:
        return frozenset(int(part) for part in self.tg_allowed_user_ids.split(",") if part.strip())

    @property
    def digest_time_objects(self) -> tuple[time, ...]:
        return _parse_digest_times(self.digest_times)


def _parse_digest_times(value: str) -> tuple[time, ...]:
    parts = [part.strip() for part in value.split(",") if part.strip()]
    if not parts:
        raise ValueError("DIGEST_TIMES must contain at least one HH:MM value")
    try:
        return tuple(time.fromisoformat(part) for part in parts)
    except ValueError as exc:
        raise ValueError("DIGEST_TIMES must be comma-separated HH:MM values") from exc


class RepoOverride(BaseModel):
    default_branch: str | None = None
    test_command: str | None = None
    install_command: str | None = None
    check_timeout: int | None = Field(default=None, ge=1)


class ReposConfig(BaseModel):
    org: str = Field(min_length=1)
    exclude: list[str] = Field(default_factory=list)
    overrides: dict[str, RepoOverride] = Field(default_factory=dict)

    def is_excluded(self, repo: str) -> bool:
        return repo in self.exclude or f"{self.org}/{repo}" in self.exclude


def load_repos(path: Path, *, expected_org: str | None = None) -> ReposConfig:
    config = ReposConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    if expected_org is not None and config.org != expected_org:
        raise ValueError(f"ORG ({expected_org}) does not match repos.yaml org ({config.org})")
    return config


def load_settings() -> Settings:
    """Build settings from the environment (mypy cannot see pydantic-settings' env init)."""
    return Settings()  # type: ignore[call-arg]
