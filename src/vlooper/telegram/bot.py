"""aiogram application: deny-all middleware, polling, commands and digests."""

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.dispatcher.middlewares.user_context import EVENT_CONTEXT_KEY, EventContext
from aiogram.types import CallbackQuery, Message, TelegramObject

from vlooper.config import Settings
from vlooper.github.client import Gh
from vlooper.github.scanner import Scanner
from vlooper.telegram.commands import Commands
from vlooper.telegram.control import Control
from vlooper.telegram.notify import Notifier

log = logging.getLogger(__name__)


class AllowListMiddleware(BaseMiddleware):
    """Drop every update from outside the owner's private chat without a reply."""

    def __init__(self, allowed: frozenset[int], chat_id: int) -> None:
        self._allowed = allowed
        self._chat_id = chat_id

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        context = data.get(EVENT_CONTEXT_KEY)
        if not isinstance(context, EventContext):
            return None
        if context.user_id not in self._allowed or context.chat_id != self._chat_id:
            return None
        return await handler(event, data)


def build_dispatcher(commands: Commands, notifier: Notifier, settings: Settings) -> Dispatcher:
    dispatcher = Dispatcher()
    dispatcher.update.middleware(
        AllowListMiddleware(settings.allowed_telegram_ids, settings.tg_chat_id)
    )
    router = Router()

    @router.message(F.text)
    async def on_message(message: Message) -> None:
        if message.from_user is None or message.text is None:
            return
        for reply in await commands.handle_message(message.from_user.id, message.text):
            await notifier.send(reply.text, reply.keyboard)

    @router.callback_query(F.data)
    async def on_callback(callback: CallbackQuery) -> None:
        if callback.from_user is None or callback.data is None:
            return
        await callback.answer()
        for reply in await commands.handle_callback(callback.from_user.id, callback.data):
            await notifier.send(reply.text, reply.keyboard)

    dispatcher.include_router(router)
    return dispatcher


class TelegramApp:
    def __init__(
        self,
        *,
        settings: Settings,
        pool: asyncpg.Pool,
        gh: Gh,
        scanner: Scanner,
        control: Control,
    ) -> None:
        proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
        session = AiohttpSession(proxy=proxy) if proxy else AiohttpSession()
        self._bot = Bot(token=settings.tg_bot_token.get_secret_value(), session=session)
        self._notifier = Notifier(bot=self._bot, pool=pool, settings=settings)
        self._commands = Commands(
            pool=pool,
            settings=settings,
            gh=gh,
            scanner=scanner,
            control=control,
        )
        self._dispatcher = build_dispatcher(self._commands, self._notifier, settings)
        self._closing = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def notifier(self) -> Notifier:
        return self._notifier

    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._poll(), name="telegram-polling"),
            asyncio.create_task(self._notifier.digest_loop(self._closing), name="telegram-digest"),
        ]

    async def _poll(self) -> None:
        try:
            await self._dispatcher.start_polling(
                self._bot, handle_signals=False, close_bot_session=False
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("telegram polling stopped")

    async def close(self) -> None:
        self._closing.set()
        with suppress(Exception):
            await self._dispatcher.stop_polling()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self._notifier.close()
        await self._bot.session.close()
