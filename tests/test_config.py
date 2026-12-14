import pytest
from pydantic import ValidationError

from vlooper.config import load_settings


def test_missing_db_dsn_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DB_DSN", raising=False)
    with pytest.raises(ValidationError):
        load_settings()


def test_empty_db_dsn_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_DSN", "")
    with pytest.raises(ValidationError):
        load_settings()


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_DSN", "postgresql://u:p@localhost:5432/vlooper_db")
    settings = load_settings()
    assert settings.http_port == 8090
    assert settings.log_level == "INFO"
