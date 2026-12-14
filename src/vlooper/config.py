"""Process configuration. Values come from the environment; missing required ones fail fast."""

from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Settings consumed by the code that exists today; fields grow with each phase."""

    model_config = SettingsConfigDict(extra="ignore")

    db_dsn: str
    http_port: int = Field(default=8090, ge=1, le=65535)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("db_dsn")
    @classmethod
    def _check_dsn(cls, value: str) -> str:
        if not value.startswith(("postgres://", "postgresql://")):
            raise ValueError("DB_DSN must be a postgres:// or postgresql:// URL")
        return value


def load_settings() -> Settings:
    """Build settings from the environment (mypy cannot see pydantic-settings' env init)."""
    return Settings()  # type: ignore[call-arg]
