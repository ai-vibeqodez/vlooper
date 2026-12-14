"""OpenCode V2 subprocess runner: NDJSON events, transcript, usage and abort."""

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from vlooper.agent.guard import LoopGuard
from vlooper.agent.process import ProcessGroup
from vlooper.agent.transcript import Transcript
from vlooper.logging import redact
from vlooper.models import RunOutcome, RunResult, RunUsage

log = logging.getLogger(__name__)

ProgressSource = Callable[[], Awaitable[str]]

_ENV_NAMES = frozenset({"PATH", "HOME", "LANG", "DEEPSEEK_API_KEY"})
_NETWORK_NAMES = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR"}
)
_ENV_PREFIXES = ("OPENCODE_", "XDG_")
_ALLOWED_NAMES = _ENV_NAMES | _NETWORK_NAMES


def opencode_env(source: Mapping[str, str], api_key: SecretStr) -> dict[str, str]:
    """Keep only the contract environment plus OpenCode-specific variables."""
    env = {
        name: value
        for name, value in source.items()
        if name.upper() in _ALLOWED_NAMES or name.startswith(_ENV_PREFIXES)
    }
    env["DEEPSEEK_API_KEY"] = api_key.get_secret_value()
    return env


def build_argv(
    *,
    binary: str,
    title: str | None,
    model: str,
    agent: str,
    session_id: str,
    prompt: str,
) -> list[str]:
    args = [binary, "--standalone", "run", "--format", "json", "--auto"]
    if title:
        args += ["--title", title]
    args += ["-m", model, "--agent", agent, "--session", session_id, prompt]
    return [arg.replace("\x00", "\ufffd") for arg in args]


def _event_error(event: Mapping[str, Any]) -> str | None:
    error = event.get("error")
    if not isinstance(error, Mapping):
        return None
    kind = str(error.get("type") or "")
    message = str(error.get("message") or "")
    if kind and message:
        return f"{kind}: {message}"
    return kind or message or None


def _int(value: Any) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _add_tokens(usage: RunUsage, part: Mapping[str, Any]) -> None:
    tokens = part.get("tokens")
    if not isinstance(tokens, Mapping):
        return
    cache = tokens.get("cache")
    cache = cache if isinstance(cache, Mapping) else {}
    usage.input_tokens += _int(tokens.get("input"))
    usage.output_tokens += _int(tokens.get("output"))
    usage.reasoning_tokens += _int(tokens.get("reasoning"))
    usage.cache_read_tokens += _int(cache.get("read"))
    usage.cache_write_tokens += _int(cache.get("write"))


def _cost(usage: RunUsage, part: Mapping[str, Any]) -> None:
    value = part.get("cost")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        usage.cost_usd += float(value)


class OpenCodeRunner:
    """One OpenCode process per run, with a private session and a zstd transcript."""

    def __init__(
        self,
        *,
        data_dir: Path,
        api_key: SecretStr,
        binary: str = "opencode",
        env: Mapping[str, str] | None = None,
        abort_grace_seconds: float = 10.0,
        watch_interval: float = 0.5,
    ) -> None:
        if not api_key.get_secret_value().strip():
            raise ValueError("OpenCode requires a non-empty DEEPSEEK_API_KEY")
        if abort_grace_seconds <= 0:
            raise ValueError("abort_grace_seconds must be positive")
        if watch_interval <= 0:
            raise ValueError("watch_interval must be positive")
        self._data_dir = data_dir
        self._api_key = api_key
        self._binary = binary
        self._env = env
        self._abort_grace_seconds = abort_grace_seconds
        self._watch_interval = watch_interval

    async def _watch(
        self,
        child: ProcessGroup,
        guard: LoopGuard,
        cancel: asyncio.Event | None,
        progress: ProgressSource | None,
        abort: Callable[[str], None],
    ) -> None:
        while child.returncode is None:
            if cancel is not None and cancel.is_set():
                abort("cancelled")
                return
            trip = None
            if progress is not None:
                try:
                    state = await progress()
                except Exception:
                    log.exception("file-progress probe failed")
                else:
                    trip = guard.sample_progress(state)
            if trip is None:
                trip = guard.check()
            if trip is not None:
                abort(trip.value)
                return
            await asyncio.sleep(self._watch_interval)

    async def run(
        self,
        *,
        task_id: int,
        run_id: int,
        title: str | None,
        prompt: str,
        model: str,
        cwd: Path,
        session_id: str | None = None,
        agent: str = "vlooper",
        guard: LoopGuard | None = None,
        cancel: asyncio.Event | None = None,
        progress: ProgressSource | None = None,
    ) -> RunResult:
        session = session_id or f"ses_{secrets.token_hex(12)}"
        guard = guard if guard is not None else LoopGuard()
        transcript_path = self._data_dir / "logs" / str(task_id) / f"{run_id}.ndjson.zst"
        source = self._env if self._env is not None else os.environ
        env = opencode_env(source, self._api_key)
        argv = build_argv(
            binary=self._binary,
            title=title,
            model=model,
            agent=agent,
            session_id=session,
            prompt=prompt,
        )
        child = await ProcessGroup.spawn(
            argv,
            cwd=cwd,
            env=env,
            grace_seconds=self._abort_grace_seconds,
        )
        try:
            transcript = Transcript(transcript_path)
        except OSError:
            await child.close()
            raise
        stdout = child.stdout
        started = time.monotonic()
        abort_reason: str | None = None

        def abort(reason: str) -> None:
            nonlocal abort_reason
            if abort_reason is None:
                abort_reason = reason
                child.abort()

        log.info(
            "opencode run started",
            extra={
                "task_id": task_id,
                "run_id": run_id,
                "session_id": session,
                "model": model,
                "transcript": str(transcript_path),
            },
        )
        watch = asyncio.create_task(self._watch(child, guard, cancel, progress, abort))
        usage = RunUsage()
        summary = ""
        error: str | None = None
        steps = 0
        retries = 0
        try:
            while True:
                raw_line = await stdout.readline()
                if not raw_line:
                    break
                text = raw_line.decode("utf-8", errors="replace")
                transcript.write(text)
                try:
                    parsed = json.loads(text)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
                if not isinstance(parsed, dict):
                    continue
                event: Mapping[str, Any] = parsed
                kind = event.get("type")
                part = event.get("part")
                part = part if isinstance(part, Mapping) else {}
                if kind == "text":
                    content = part.get("text")
                    if isinstance(content, str) and content.strip():
                        summary = redact(content).strip()
                elif kind == "step_start":
                    steps += 1
                elif kind == "step_finish":
                    _add_tokens(usage, part)
                    _cost(usage, part)
                elif kind == "error":
                    error = redact(_event_error(event) or "OpenCode error")
                elif kind == "retry":
                    retries += 1
                trip = guard.observe(event)
                if trip is not None:
                    abort(trip.value)
            exit_code = await child.wait()
            stderr_tail = await child.stderr_tail()
        finally:
            watch.cancel()
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await watch
            finally:
                await child.close()
                transcript.close()
        duration = time.monotonic() - started
        if abort_reason is not None:
            outcome: RunOutcome = "interrupted"
            reason: str | None = abort_reason
        elif exit_code == 0:
            outcome, reason = "completed", None
        else:
            outcome, reason = "failed", f"exit_{exit_code}"
        log.info(
            "opencode run finished",
            extra={
                "task_id": task_id,
                "run_id": run_id,
                "session_id": session,
                "model": model,
                "outcome": outcome,
                "reason": reason,
                "error": error,
                "retries": retries,
                "cost": usage.cost_usd,
                "tokens": usage.total_tokens,
                "steps": steps,
                "exit_code": exit_code,
                "duration_seconds": duration,
            },
        )
        return RunResult(
            session_id=session,
            exit_code=exit_code,
            outcome=outcome,
            reason=reason,
            summary=summary,
            error=error,
            usage=usage,
            transcript_path=transcript_path,
            stderr_tail=redact(stderr_tail),
            duration_seconds=duration,
            steps=steps,
        )
