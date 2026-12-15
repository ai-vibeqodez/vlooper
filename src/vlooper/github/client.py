"""Thin async wrapper around the `gh` CLI."""

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, NoReturn
from urllib.parse import urlencode

from vlooper.logging import redact

log = logging.getLogger(__name__)

RETRY_ATTEMPTS = 3
_RETRY_BASE_DELAY = 1.0
_HTTP_5XX = re.compile(r"\bhttp 5\d\d\b")
_TRANSIENT_MARKERS = (
    "something went wrong while executing your query",
    "an error occurred while executing",
    "internal server error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "connection reset",
    "connection refused",
    "connection aborted",
    "connection closed",
    "unexpected eof",
    "temporary failure in name resolution",
    "temporarily unavailable",
    "timed out",
    "timeout",
)


class TokenRole(StrEnum):
    ENGINEER = "engineer"
    REVIEWER = "reviewer"


class GhError(RuntimeError):
    def __init__(self, message: str, *, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


class GhAuthError(GhError):
    pass


class GhNotFoundError(GhError):
    pass


class GhRateLimitError(GhError):
    def __init__(
        self,
        message: str,
        *,
        reset_at: datetime | None = None,
        returncode: int | None = None,
        stderr: str = "",
    ) -> None:
        super().__init__(message, returncode=returncode, stderr=stderr)
        self.reset_at = reset_at


_PASSTHROUGH_ENV = (
    "PATH",
    "HOME",
    "LANG",
    "GH_CONFIG_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "ALL_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "all_proxy",
)


def base_env() -> dict[str, str]:
    """Variables gh/git need; the caller adds the credential."""
    env: dict[str, str] = {}
    for name in _PASSTHROUGH_ENV:
        value = os.environ.get(name)
        if value:
            env[name] = value
    return env


def rate_limit_delay(
    reset_at: datetime | None, *, fallback: float, now: datetime | None = None
) -> float:
    """Seconds to wait for GitHub's rate-limit reset, never less than one second."""
    if reset_at is None:
        return fallback
    current = datetime.now(UTC) if now is None else now
    return max((reset_at - current).total_seconds(), 1.0)


def is_transient_error(error: GhError) -> bool:
    """Whether a gh failure is a server/transport hiccup worth retrying."""
    if isinstance(error, (GhAuthError, GhNotFoundError, GhRateLimitError)):
        return False
    text = (error.stderr or str(error)).lower()
    return bool(_HTTP_5XX.search(text)) or any(marker in text for marker in _TRANSIENT_MARKERS)


def retry_delay(attempt: int) -> float:
    """Exponential delay in seconds before the next attempt (1-based)."""
    return _RETRY_BASE_DELAY * (2.0 ** (attempt - 1))


async def retry_transient[T](operation: Callable[[], Awaitable[T]]) -> T:
    """Retry a read or an idempotent operation on a transient GitHub failure."""
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            return await operation()
        except GhError as exc:
            if attempt >= RETRY_ATTEMPTS or not is_transient_error(exc):
                raise
            delay = retry_delay(attempt)
            log.warning(
                "transient GitHub failure; retrying",
                extra={"attempt": attempt, "delay": delay, "error": str(exc)[:300]},
            )
            await asyncio.sleep(delay)
    raise AssertionError("retry loop exhausted")


class Gh:
    def __init__(
        self,
        engineer_token: str,
        reviewer_token: str,
        *,
        gh_bin: str = "gh",
        timeout: float = 120.0,
    ) -> None:
        self._tokens = {
            TokenRole.ENGINEER: engineer_token,
            TokenRole.REVIEWER: reviewer_token,
        }
        self._gh_bin = gh_bin
        self._timeout = timeout

    async def run(
        self,
        args: Sequence[str],
        *,
        role: TokenRole = TokenRole.ENGINEER,
        input_text: str | None = None,
    ) -> str:
        token = self._tokens[role].strip()
        if not token:
            raise GhAuthError(f"no GitHub token configured for role {role}")
        returncode, stdout, stderr = await self._communicate(args, self._env(token), input_text)
        if returncode != 0:
            await self._raise_for(stderr or stdout, returncode, token)
        return stdout

    async def run_text(
        self,
        args: Sequence[str],
        *,
        role: TokenRole = TokenRole.ENGINEER,
        input_text: str | None = None,
    ) -> str:
        return (await self.run(args, role=role, input_text=input_text)).strip()

    async def run_json(
        self,
        args: Sequence[str],
        *,
        role: TokenRole = TokenRole.ENGINEER,
        input_text: str | None = None,
    ) -> Any:
        """Run a read-only JSON command, retrying a transient server or transport failure."""
        output = await retry_transient(lambda: self.run(args, role=role, input_text=input_text))
        try:
            return json.loads(output)
        except json.JSONDecodeError as exc:
            raise GhError(f"gh returned invalid JSON: {redact(output[:200])}") from exc

    async def api_all(
        self,
        path: str,
        params: Mapping[str, str] | None = None,
        *,
        role: TokenRole = TokenRole.ENGINEER,
    ) -> list[dict[str, Any]]:
        """GET every page of a REST list endpoint and return its object items."""
        items: list[dict[str, Any]] = []
        for page in range(1, 51):
            query = urlencode({**(params or {}), "per_page": "100", "page": str(page)})
            data = await self.run_json(["api", f"{path}?{query}"], role=role)
            if not isinstance(data, list):
                raise GhError(f"gh api {path} returned an unexpected payload")
            items.extend(item for item in data if isinstance(item, dict))
            if len(data) < 100:
                return items
        raise GhError(f"gh api {path} exceeded 50 pages")

    def _env(self, token: str) -> dict[str, str]:
        return {
            **base_env(),
            "GH_TOKEN": token,
            "GH_PROMPT_DISABLED": "1",
            "NO_COLOR": "1",
        }

    async def _communicate(
        self, args: Sequence[str], env: dict[str, str], input_text: str | None
    ) -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                self._gh_bin,
                *args,
                stdin=asyncio.subprocess.PIPE
                if input_text is not None
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
        except OSError as exc:
            raise GhError(f"cannot execute {self._gh_bin}: {exc}") from exc
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input_text.encode() if input_text is not None else None),
                timeout=self._timeout,
            )
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise GhError(f"gh {' '.join(args[:2])} timed out after {self._timeout}s") from None
        return (
            proc.returncode or 0,
            stdout.decode("utf-8", "replace"),
            stderr.decode("utf-8", "replace"),
        )

    async def _raise_for(self, text: str, returncode: int, token: str) -> NoReturn:
        message = redact(text.strip())
        lower = text.lower()
        if "rate limit" in lower:
            reset_at = await self._rate_limit_reset(token)
            raise GhRateLimitError(
                message, reset_at=reset_at, returncode=returncode, stderr=message
            )
        if any(
            marker in lower
            for marker in (
                "bad credentials",
                "authentication",
                "not logged in",
                "http 401",
                "requires authentication",
            )
        ):
            raise GhAuthError(message, returncode=returncode, stderr=message)
        if any(
            marker in lower
            for marker in ("not found", "could not resolve to a repository", "http 404")
        ):
            raise GhNotFoundError(message, returncode=returncode, stderr=message)
        raise GhError(message, returncode=returncode, stderr=message)

    async def _rate_limit_reset(self, token: str) -> datetime | None:
        returncode, stdout, _ = await self._communicate(
            ["api", "rate_limit", "--jq", ".resources.core.reset"], self._env(token), None
        )
        if returncode != 0:
            return None
        try:
            return datetime.fromtimestamp(int(stdout.strip()), UTC)
        except ValueError:
            return None
