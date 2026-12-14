"""Shared fixtures for the OpenCode runner tests."""

import asyncio
import os
from pathlib import Path
from typing import Any

import zstandard

from vlooper.agent.opencode import OpenCodeRunner


def step_start() -> dict[str, Any]:
    return {"type": "step_start", "part": {"type": "step-start"}}


def text_event(value: str) -> dict[str, Any]:
    return {"type": "text", "part": {"type": "text", "text": value}}


def tool_use(input_value: Any) -> dict[str, Any]:
    return {
        "type": "tool_use",
        "part": {"type": "tool", "tool": "bash", "state": {"input": input_value}},
    }


def step_finish(*, cost: float, tokens: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "step_finish",
        "part": {"type": "step-finish", "cost": cost, "tokens": tokens},
    }


def read_transcript(path: Path) -> str:
    with path.open("rb") as raw:
        return zstandard.ZstdDecompressor().stream_reader(raw).read().decode("utf-8")


def make_runner(tmp_path: Path, binary: Path, **kwargs: Any) -> OpenCodeRunner:
    return OpenCodeRunner(
        data_dir=tmp_path / "data",
        provider_env=kwargs.pop("provider_env", {"DEEPSEEK_API_KEY": "sk-child-test-key"}),
        binary=str(binary),
        abort_grace_seconds=kwargs.pop("abort_grace_seconds", 0.2),
        watch_interval=kwargs.pop("watch_interval", 0.02),
        **kwargs,
    )


async def wait_until(path: Path) -> None:
    for _ in range(200):
        if os.path.exists(path):  # noqa: ASYNC240 - tiny test-only start probe
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"{path} was not created")
