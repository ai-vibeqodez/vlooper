import asyncio
from datetime import datetime, time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from zoneinfo import ZoneInfo

from aiogram import Bot

from tests.pipeline_support import _settings
from vlooper.db import create_pool, finish_run, get_task, insert_task, start_run
from vlooper.models import RunUsage, State
from vlooper.telegram import views
from vlooper.telegram.notify import Notifier, next_digest


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.next_id = 0

    async def send_message(self, **kwargs: Any) -> SimpleNamespace:
        self.next_id += 1
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=self.next_id)

    async def edit_message_text(self, **kwargs: Any) -> None:
        self.edits.append(kwargs)


def test_status_card_is_reused_and_edits_are_throttled(tmp_path: Path, clean_db: str) -> None:
    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            settings = _settings(clean_db, tmp_path)
            fake = FakeBot()
            notifier = Notifier(
                bot=cast(Bot, fake),
                pool=pool,
                settings=settings,
                interval=100.0,
            )
            task = await insert_task(
                pool,
                repo="demo",
                kind="issue",
                number=1,
                state=State.IMPLEMENTING,
                pr_number=7,
            )
            assert task is not None
            await notifier.notify_task(task, None)
            assert len(fake.sent) == 1
            assert len(fake.edits) == 0
            markup = fake.sent[0]["reply_markup"]
            assert markup is not None
            buttons = [button.text for row in markup.inline_keyboard for button in row]
            assert buttons == ["Stop", "Open PR"]
            card = await pool.fetchrow(
                "SELECT message_id FROM tg_messages WHERE task_id = $1", task.id
            )
            assert card is not None and card["message_id"] == 1
            await notifier.notify_task(task, "second state")
            assert len(fake.sent) == 1
            assert len(fake.edits) == 0
            await notifier.close()

            fast = Notifier(
                bot=cast(Bot, fake),
                pool=pool,
                settings=settings,
                interval=0.0,
            )
            await fast.notify_task(task, "edited")
            assert len(fake.sent) == 1
            assert len(fake.edits) == 1
            assert fake.edits[0]["message_id"] == 1
            count = await pool.fetchval(
                "SELECT count(*) FROM tg_messages WHERE task_id = $1", task.id
            )
            assert count == 1
            await fast.close()
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_next_digest_respects_the_configured_zone() -> None:
    zone = ZoneInfo("Asia/Krasnoyarsk")
    times = (time(9, 0), time(21, 0))
    morning = datetime(2026, 12, 14, 8, 0, tzinfo=zone)
    assert next_digest(morning, times) == datetime(2026, 12, 14, 9, 0, tzinfo=zone)
    evening = datetime(2026, 12, 14, 22, 0, tzinfo=zone)
    assert next_digest(evening, times) == datetime(2026, 12, 15, 9, 0, tzinfo=zone)


def test_digest_lists_queue_waiting_and_spend(tmp_path: Path, clean_db: str) -> None:
    async def scenario() -> str:
        pool = await create_pool(clean_db)
        try:
            settings = _settings(clean_db, tmp_path)
            queued = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert queued is not None
            ready = await insert_task(
                pool,
                repo="demo",
                kind="issue",
                number=2,
                state=State.READY,
                pr_number=7,
            )
            assert ready is not None
            finished = await insert_task(
                pool,
                repo="demo",
                kind="issue",
                number=3,
                state=State.DONE,
            )
            assert finished is not None
            blocked = await insert_task(
                pool,
                repo="demo",
                kind="issue",
                number=4,
                state=State.BLOCKED,
            )
            assert blocked is not None
            run_id = await start_run(
                pool,
                finished.id,
                role="implement",
                model="deepseek/deepseek-flash#high",
                session_id="ses_test",
                prompt_hash="hash",
            )
            await finish_run(
                pool,
                run_id,
                outcome="completed",
                reason=None,
                model="deepseek/deepseek-flash#high",
                session_id="ses_test",
                usage=RunUsage(cost_usd=0.25),
                log_path="",
            )
            return await views.digest_text(pool, settings)
        finally:
            await pool.close()

    digest = asyncio.run(scenario())
    assert "Queue: 1" in digest
    assert "blocked: 1" in digest
    assert "Ready to merge: 1" in digest
    assert "pull/7" in digest
    assert "DONE 1" in digest
    assert "today $0.2500" in digest
    assert "Disk:" in digest


def test_stopped_task_also_sends_an_alert(tmp_path: Path, clean_db: str) -> None:
    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            settings = _settings(clean_db, tmp_path)
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None
            await pool.execute(
                "UPDATE tasks SET state = 'STOPPED', last_error = 'steps' WHERE id = $1",
                task.id,
            )
            refreshed = await get_task(pool, task.id)
            assert refreshed is not None
            fake = FakeBot()
            notifier = Notifier(
                bot=cast(Bot, fake),
                pool=pool,
                settings=settings,
                interval=0.0,
            )
            await notifier.notify_task(refreshed, "steps")
            assert len(fake.sent) == 2
            assert "Alert (stopped)" in fake.sent[1]["text"]
            assert "steps" in fake.sent[1]["text"]
            await notifier.close()
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_blocked_task_sends_an_alert_with_the_question(tmp_path: Path, clean_db: str) -> None:
    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            settings = _settings(clean_db, tmp_path)
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None
            await pool.execute(
                "UPDATE tasks SET state = 'BLOCKED', last_error = 'Keep the old API?' "
                "WHERE id = $1",
                task.id,
            )
            refreshed = await get_task(pool, task.id)
            assert refreshed is not None
            fake = FakeBot()
            notifier = Notifier(
                bot=cast(Bot, fake),
                pool=pool,
                settings=settings,
                interval=0.0,
            )
            await notifier.notify_task(refreshed, "Keep the old API?")
            assert len(fake.sent) == 2
            assert "Alert (blocked)" in fake.sent[1]["text"]
            assert "Keep the old API?" in fake.sent[1]["text"]
            await notifier.close()
        finally:
            await pool.close()

    asyncio.run(scenario())
