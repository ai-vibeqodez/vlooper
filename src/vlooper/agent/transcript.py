"""Streaming redacted NDJSON transcript."""

from pathlib import Path

import zstandard

from vlooper.logging import redact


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
