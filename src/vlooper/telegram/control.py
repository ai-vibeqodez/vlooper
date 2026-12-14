"""Shared worker control state for Telegram commands."""

import asyncio


class Control:
    """The owner's pause switch and the cancel handle for the current task."""

    def __init__(self) -> None:
        self._paused = False
        self._current_task_id: int | None = None
        self._cancel: asyncio.Event | None = None

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def current_task_id(self) -> int | None:
        return self._current_task_id

    def begin(self, task_id: int) -> asyncio.Event:
        cancel = asyncio.Event()
        self._current_task_id = task_id
        self._cancel = cancel
        return cancel

    def end(self, task_id: int) -> None:
        if self._current_task_id == task_id:
            self._current_task_id = None
            self._cancel = None

    def stop_current(self) -> int | None:
        task_id = self._current_task_id
        if task_id is not None and self._cancel is not None:
            self._cancel.set()
        return task_id

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False
