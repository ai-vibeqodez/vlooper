"""Telegram delivery: status cards, alerts and digest scheduling."""

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from datetime import time as dt_time
from zoneinfo import ZoneInfo

import asyncpg
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from vlooper.config import Settings
from vlooper.logging import redact
from vlooper.models import State, Task
from vlooper.telegram import views

log = logging.getLogger(__name__)

_RUNNING_STATES = frozenset(
    {
        State.PREPARING,
        State.IMPLEMENTING,
        State.CHECKING,
        State.FIXING,
        State.PUSHING,
        State.PR_OPEN,
        State.REVIEWING,
        State.FIXING_REVIEW,
    }
)
_RETRYABLE_STATES = frozenset({State.STOPPED, State.FAILED, State.CANCELLED})


def _chunks(text: str, limit: int = 3900) -> list[str]:
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    return chunks


def next_digest(now: datetime, times: tuple[dt_time, ...]) -> datetime:
    candidates: list[datetime] = []
    for at in times:
        candidate = datetime.combine(now.date(), at, tzinfo=now.tzinfo)
        if candidate <= now:
            candidate += timedelta(days=1)
        candidates.append(candidate)
    return min(candidates)


class Notifier:
    """Sends to the owner's chat and keeps one throttled status card per task."""

    def __init__(
        self,
        *,
        bot: Bot,
        pool: asyncpg.Pool,
        settings: Settings,
        interval: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._bot = bot
        self._pool = pool
        self._settings = settings
        self._interval = interval
        self._clock = clock
        self._lock = asyncio.Lock()
        self._last_edit: dict[int, float] = {}
        self._latest: dict[int, tuple[Task, str]] = {}
        self._pending: dict[int, asyncio.Task[None]] = {}

    async def send(self, text: str, keyboard: InlineKeyboardMarkup | None = None) -> int:
        chunks = _chunks(text or "…")
        message_id = 0
        for index, chunk in enumerate(chunks):
            markup = keyboard if index == len(chunks) - 1 else None
            message = await self._bot.send_message(
                chat_id=self._settings.tg_chat_id, text=chunk, reply_markup=markup
            )
            message_id = message.message_id
        return message_id

    async def alert(self, kind: str, text: str) -> None:
        try:
            await self.send(f"Alert ({kind}): {text}")
        except Exception:
            log.exception("telegram alert failed", extra={"alert": kind})

    async def notify_task(self, task: Task, note: str | None) -> None:
        text = await views.status_text(self._pool, task, self._settings, note=note)
        await self._show_card(task, text)
        if task.state in {State.STOPPED, State.FAILED, State.BLOCKED}:
            reason = task.last_error or task.state.value
            link = ""
            if task.pr_number is not None:
                link = f" https://github.com/{self._settings.org}/{task.repo}/pull/{task.pr_number}"
            await self.alert(task.state.value.lower(), f"Task #{task.id}: {reason}.{link}")

    def _card_keyboard(self, task: Task) -> InlineKeyboardMarkup | None:
        buttons: list[InlineKeyboardButton] = []
        if task.state in _RUNNING_STATES:
            buttons.append(InlineKeyboardButton(text="Stop", callback_data=f"stop:{task.id}"))
        elif task.state in _RETRYABLE_STATES:
            buttons.append(InlineKeyboardButton(text="Retry", callback_data=f"retry:{task.id}"))
        if task.pr_number is not None:
            buttons.append(
                InlineKeyboardButton(
                    text="Open PR",
                    url=f"https://github.com/{self._settings.org}/{task.repo}"
                    f"/pull/{task.pr_number}",
                )
            )
        if not buttons:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[buttons])

    async def _show_card(self, task: Task, text: str) -> None:
        task_id = task.id
        async with self._lock:
            card = await self._card_id(task_id)
            now = self._clock()
            if card is None:
                message_id = await self.send(text, self._card_keyboard(task))
                await self._save_card(task_id, message_id)
                self._last_edit[task_id] = now
                return
            if now - self._last_edit.get(task_id, -self._interval) >= self._interval:
                await self._edit_card(card, text, self._card_keyboard(task))
                self._last_edit[task_id] = now
                return
            self._latest[task_id] = (task, text)
            if task_id not in self._pending:
                delay = max(self._interval - (now - self._last_edit.get(task_id, now)), 0.0)
                self._pending[task_id] = asyncio.create_task(self._flush(task_id, delay))

    async def _flush(self, task_id: int, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            async with self._lock:
                self._pending.pop(task_id, None)
                pending = self._latest.pop(task_id, None)
                if pending is None:
                    return
                task, text = pending
                card = await self._card_id(task_id)
                if card is None:
                    card = await self.send(text, self._card_keyboard(task))
                    await self._save_card(task_id, card)
                else:
                    await self._edit_card(card, text, self._card_keyboard(task))
                self._last_edit[task_id] = self._clock()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("telegram status card update failed", extra={"task_id": task_id})

    async def _edit_card(
        self, message_id: int, text: str, keyboard: InlineKeyboardMarkup | None
    ) -> None:
        try:
            await self._bot.edit_message_text(
                chat_id=self._settings.tg_chat_id,
                message_id=message_id,
                text=text,
                reply_markup=keyboard,
            )
        except TelegramAPIError as exc:
            if "message is not modified" not in str(exc).lower():
                log.warning("telegram status edit failed: %s", redact(str(exc)))

    async def _card_id(self, task_id: int) -> int | None:
        value = await self._pool.fetchval(
            "SELECT message_id FROM tg_messages WHERE task_id = $1", task_id
        )
        return None if value is None else int(value)

    async def _save_card(self, task_id: int, message_id: int) -> None:
        await self._pool.execute(
            """
            INSERT INTO tg_messages (task_id, message_id) VALUES ($1, $2)
            ON CONFLICT (task_id) DO UPDATE
            SET message_id = EXCLUDED.message_id, updated_at = now()
            """,
            task_id,
            message_id,
        )

    async def digest_loop(self, stop: asyncio.Event) -> None:
        tzinfo = ZoneInfo(self._settings.tz)
        times = self._settings.digest_time_objects
        while not stop.is_set():
            now = datetime.now(tzinfo)
            delay = (next_digest(now, times) - now).total_seconds()
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=delay)
                return
            try:
                await self.send(await views.digest_text(self._pool, self._settings))
            except Exception:
                log.exception("digest delivery failed")

    async def close(self) -> None:
        pending = list(self._pending.values())
        self._pending.clear()
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
