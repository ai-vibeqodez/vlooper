import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from tests.pipeline_support import _settings
from vlooper.__main__ import _worker_loop
from vlooper.config import ReposConfig
from vlooper.db import create_pool
from vlooper.github.client import Gh, GhAuthError, GhRateLimitError
from vlooper.github.scanner import Scanner
from vlooper.models import Task
from vlooper.telegram.control import Control


class AuthFailScanner:
    def __init__(self) -> None:
        self.calls = 0

    async def scan(self) -> list[object]:
        self.calls += 1
        raise GhAuthError("HTTP 401: Bad credentials")


class RateLimitScanner:
    def __init__(self, stop: asyncio.Event) -> None:
        self.calls = 0
        self.called_at: list[float] = []
        self._stop = stop

    async def scan(self) -> list[object]:
        self.calls += 1
        self.called_at.append(time.monotonic())
        if self.calls == 1:
            raise GhRateLimitError(
                "API rate limit exceeded",
                reset_at=datetime.now(UTC) + timedelta(seconds=0.01),
            )
        self._stop.set()
        return []


def test_worker_auth_failure_alerts_and_blocks_intake(tmp_path: Path, clean_db: str) -> None:
    settings = _settings(clean_db, tmp_path)
    repos = ReposConfig(org="ai-warevo", exclude=["vpsqa"])
    scanner = AuthFailScanner()
    alerts: list[tuple[str, str]] = []

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            control = Control()
            stop = asyncio.Event()

            async def notify(_task: Task, _note: str | None) -> None:
                raise AssertionError("no task should run")

            async def alert(kind: str, text: str) -> None:
                alerts.append((kind, text))
                stop.set()

            await _worker_loop(
                settings,
                repos,
                pool,
                Gh("engineer-test-token", "reviewer-test-token"),
                cast(Scanner, scanner),
                control,
                notify,
                alert,
                stop,
                provider_env={"DEEPSEEK_API_KEY": "worker-test-key"},
                model_default="deepseek/deepseek-flash#high",
                model_escalated="deepseek/deepseek-v4-pro#high",
            )
            assert scanner.calls == 1
            assert control.blocked_reason == "github_auth"
        finally:
            await pool.close()

    asyncio.run(scenario())
    assert alerts and alerts[0][0] == "github_auth"


def test_worker_backs_off_until_rate_limit_reset(tmp_path: Path, clean_db: str) -> None:
    settings = _settings(clean_db, tmp_path)
    repos = ReposConfig(org="ai-warevo", exclude=["vpsqa"])

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            control = Control()
            stop = asyncio.Event()
            scanner = RateLimitScanner(stop)

            async def notify(_task: Task, _note: str | None) -> None:
                raise AssertionError("no task should run")

            async def alert(kind: str, _text: str) -> None:
                raise AssertionError(f"unexpected alert {kind}")

            await _worker_loop(
                settings,
                repos,
                pool,
                Gh("engineer-test-token", "reviewer-test-token"),
                cast(Scanner, scanner),
                control,
                notify,
                alert,
                stop,
                provider_env={"DEEPSEEK_API_KEY": "worker-test-key"},
                model_default="deepseek/deepseek-flash#high",
                model_escalated="deepseek/deepseek-v4-pro#high",
            )
            assert scanner.calls == 2
            assert scanner.called_at[1] - scanner.called_at[0] >= 0.9
            assert not control.blocked
        finally:
            await pool.close()

    asyncio.run(scenario())
