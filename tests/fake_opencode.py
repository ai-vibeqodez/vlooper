"""Fake opencode executable driven by scripted NDJSON events."""

import sys
from pathlib import Path
from typing import Any


def write_fake_opencode(
    path: Path,
    events: list[dict[str, Any]],
    *,
    log_path: Path,
    delay: float = 0.0,
    stay_alive: bool = False,
    ignore_term: bool = False,
    code: int = 0,
    stderr: str = "",
) -> Path:
    source = f"""#!{sys.executable}
import json
import os
import signal
import sys
import time
from pathlib import Path

events = {events!r}
log_path = Path({str(log_path)!r})
log_path.write_text(json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}), encoding="utf-8")
if {ignore_term!r}:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if {stderr!r}:
    sys.stderr.write({stderr!r})
    sys.stderr.flush()
for event in events:
    sys.stdout.write(json.dumps(event) + "\\n")
    sys.stdout.flush()
    time.sleep({delay!r})
if {stay_alive!r}:
    time.sleep(60)
sys.exit({code!r})
"""
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)
    return path
