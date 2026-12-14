"""Streaming redacted NDJSON transcript: writing and read-only inspection."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import zstandard

from vlooper.logging import redact


@dataclass(frozen=True, slots=True)
class Activity:
    text: str | None
    tool: str | None


def transcript_lines(path: Path) -> list[str]:
    """Return the transcript lines, or an empty list when the file is absent or broken."""
    if not path.is_file():
        return []
    try:
        with path.open("rb") as raw:
            data = zstandard.ZstdDecompressor().stream_reader(raw).read()
    except (OSError, zstandard.ZstdError):
        return []
    return data.decode("utf-8", errors="replace").splitlines()


def last_activity(path: Path) -> Activity:
    text: str | None = None
    tool: str | None = None
    for line in transcript_lines(path):
        try:
            event: Any = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        part = event.get("part")
        if not isinstance(part, dict):
            continue
        if event.get("type") == "text":
            value = part.get("text")
            if isinstance(value, str) and value.strip():
                text = value.strip()
        elif event.get("type") == "tool_use":
            value = part.get("tool")
            if isinstance(value, str) and value:
                tool = value
    return Activity(text=text, tool=tool)


def tail_lines(path: Path, count: int) -> list[str]:
    if count <= 0:
        return []
    return transcript_lines(path)[-count:]


class Transcript:
    """Write each stdout line to a zstd file as it arrives."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._raw = path.open("wb")
        self._writer = zstandard.ZstdCompressor().stream_writer(self._raw, closefd=False)

    def write(self, text: str) -> None:
        self._writer.write(redact(text).encode("utf-8"))
        self._writer.flush()

    def close(self) -> None:
        self._writer.close()  # type: ignore[no-untyped-call]
        self._raw.close()
