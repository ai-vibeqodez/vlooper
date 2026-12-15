"""Parse and format the reviewer's JSON answer."""

import json
from dataclasses import dataclass
from typing import Any

from vlooper.github.review import ReviewVerdict


@dataclass(frozen=True, slots=True)
class Verdict:
    verdict: ReviewVerdict
    summary: str
    body: str
    blocking: tuple[str, ...]
    nits: tuple[str, ...]


def _strings(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        return None
    return tuple(value)


def _body(summary: str, blocking: tuple[str, ...], nits: tuple[str, ...]) -> str:
    parts = [summary.strip() or "No summary was returned by the reviewer."]
    if blocking:
        parts.append("Blocking:\n" + "\n".join(f"- {item}" for item in blocking))
    if nits:
        parts.append("Nits:\n" + "\n".join(f"- {item}" for item in nits))
    return "\n\n".join(parts)


def parse_verdict(text: str) -> Verdict | None:
    try:
        data = json.loads(text.strip())
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("verdict")
    verdict: ReviewVerdict
    if value == "approve":
        verdict = "approve"
    elif value == "request_changes":
        verdict = "request_changes"
    else:
        return None
    summary = data.get("summary")
    blocking = _strings(data.get("blocking"))
    nits = _strings(data.get("nits"))
    if not isinstance(summary, str) or blocking is None or nits is None:
        return None
    clean = summary.strip()
    return Verdict(
        verdict=verdict,
        summary=clean,
        body=_body(clean, blocking, nits),
        blocking=blocking,
        nits=nits,
    )
