"""Classify provider failures and map them to task stop reasons."""

import re
from typing import Literal

from vlooper.agent.guard import LoopGuard
from vlooper.models import RunResult
from vlooper.state import StopReason

ProviderErrorKind = Literal["billing", "rate_limit", "transport"]

_NUMBER_402 = re.compile(r"\b402\b")
_NUMBER_429 = re.compile(r"\b429\b")


def provider_error_kind(error: str | None) -> ProviderErrorKind | None:
    if not error:
        return None
    text = error.lower()
    if (
        _NUMBER_402.search(text)
        or "payment required" in text
        or "insufficient balance" in text
        or "insufficient credit" in text
        or "billing" in text
    ):
        return "billing"
    if (
        _NUMBER_429.search(text)
        or "rate limit" in text
        or "too many requests" in text
        or "free-limit" in text
    ):
        return "rate_limit"
    if any(
        marker in text
        for marker in ("timed out", "timeout", "transport", "connection reset", "econnreset")
    ):
        return "transport"
    return None


def retryable_provider_error(error: str | None) -> bool:
    return provider_error_kind(error) in {"rate_limit", "transport"}


def run_stop_reason(result: RunResult, guard: LoopGuard) -> str:
    kind = provider_error_kind(result.error)
    if kind == "billing":
        return StopReason.BILLING.value
    if guard.trip is not None:
        return guard.trip.value
    if kind in {"rate_limit", "transport"}:
        return StopReason.RATE_LIMIT.value
    if result.outcome == "interrupted" and result.reason:
        return result.reason
    return StopReason.AGENT_FAILED.value
