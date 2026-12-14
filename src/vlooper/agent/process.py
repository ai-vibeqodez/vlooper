"""Child process group with a bounded stderr tail and SIGTERM→SIGKILL abort."""

import asyncio
import contextlib
import os
import signal
from collections.abc import Mapping, Sequence
from pathlib import Path

_STDERR_TAIL = 8 * 1024
_STREAM_LIMIT = 16 * 1024 * 1024


async def _drain_stderr(stream: asyncio.StreamReader) -> str:
    data = bytearray()
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            return data.decode("utf-8", errors="replace")
        data.extend(chunk)
        if len(data) > _STDERR_TAIL:
            del data[: len(data) - _STDERR_TAIL]


class ProcessGroup:
    """A child process in its own session, so the whole group can be signalled."""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        stderr_task: asyncio.Task[str],
        grace_seconds: float,
    ) -> None:
        self._proc = proc
        self._stderr_task = stderr_task
        self._grace_seconds = grace_seconds
        self._kill_task: asyncio.Task[None] | None = None

    @classmethod
    async def spawn(
        cls,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        grace_seconds: float,
    ) -> "ProcessGroup":
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            limit=_STREAM_LIMIT,
        )
        stderr = proc.stderr
        assert stderr is not None
        return cls(proc, asyncio.create_task(_drain_stderr(stderr)), grace_seconds)

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    @property
    def stdout(self) -> asyncio.StreamReader:
        assert self._proc.stdout is not None
        return self._proc.stdout

    async def _kill_after_grace(self) -> None:
        await asyncio.sleep(self._grace_seconds)
        if self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self._proc.pid, signal.SIGKILL)

    def abort(self) -> None:
        if self._proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self._proc.pid, signal.SIGTERM)
        if self._kill_task is None:
            self._kill_task = asyncio.create_task(self._kill_after_grace())

    async def wait(self) -> int:
        return await self._proc.wait()

    async def stderr_tail(self) -> str:
        return await self._stderr_task

    async def close(self) -> None:
        if self._proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self._proc.pid, signal.SIGKILL)
            with contextlib.suppress(asyncio.CancelledError):
                await self._proc.wait()
        if not self._stderr_task.done():
            self._stderr_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._stderr_task
        if self._kill_task is not None:
            self._kill_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._kill_task
