"""Process configuration. Values come from the environment; missing required ones fail fast."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings consumed by the code that exists today; fields grow with each phase."""

    model_config = SettingsConfigDict(extra="ignore")

    db_dsn: str
    gh_token_engineer: SecretStr
    gh_token_reviewer: SecretStr
    org: str = "ai-warevo"
    owner_login: str = "loktionov129"
    bot_login: str = "ai-vibeqodez"
    reviewer_login: str = "senior-architect"
    repos_path: Path = Path("repos.yaml")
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

    @property
    def author_whitelist(self) -> frozenset[str]:
        return frozenset({self.owner_login, self.bot_login, self.reviewer_login})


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
