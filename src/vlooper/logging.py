"""Structured JSON logging with secret redaction."""

import json
import logging
import os
import re
import sys
from datetime import UTC, datetime
from typing import Any

_TOKEN_PATTERNS = (
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
)
_DSN_PASSWORD = re.compile(r"((?:postgres|postgresql)://[^:/@\s]+:)([^@\s]+)(?=@)")
_SECRET_ENV_MARKERS = ("TOKEN", "KEY", "SECRET")
_STANDARD_RECORD_FIELDS = frozenset(vars(logging.LogRecord("", 0, "", 0, "", (), None)))

_extra_secrets: tuple[str, ...] = ()


def redact(text: str) -> str:
    """Remove GitHub/Telegram/DeepSeek/DSN credentials from a text fragment."""
    for pattern in _TOKEN_PATTERNS:
        text = pattern.sub("***", text)
    text = _DSN_PASSWORD.sub(r"\1***", text)
    for secret in _extra_secrets:
        text = text.replace(secret, "***")
    return text


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD_RECORD_FIELDS:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return redact(json.dumps(payload, ensure_ascii=False, default=str))


def configure_logging(level: str) -> None:
    global _extra_secrets

    _extra_secrets = tuple(
        value
        for name, value in os.environ.items()
        if any(marker in name for marker in _SECRET_ENV_MARKERS) and len(value) >= 8
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
