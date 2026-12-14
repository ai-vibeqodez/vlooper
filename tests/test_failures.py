from pathlib import Path

import pytest

from vlooper.agent.guard import GuardLimits, LoopGuard
from vlooper.failures import provider_error_kind, retryable_provider_error, run_stop_reason
from vlooper.models import RunOutcome, RunResult, RunUsage


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("provider: 402 Payment Required", "billing"),
        ("Insufficient Balance", "billing"),
        ("API Error: 429 Too Many Requests", "rate_limit"),
        ("provider.free-limit: free tier limit reached", "rate_limit"),
        ("read timed out", "transport"),
        ("connection reset by peer", "transport"),
        ("exit_1", None),
        ("", None),
    ],
)
def test_provider_error_kinds(error: str, expected: str | None) -> None:
    assert provider_error_kind(error) == expected


def test_retryable_provider_errors() -> None:
    assert retryable_provider_error("429 Too Many Requests")
    assert retryable_provider_error("transport timeout")
    assert not retryable_provider_error("402 Payment Required")
    assert not retryable_provider_error("exit_1")
    assert not retryable_provider_error(None)


def _result(error: str, outcome: RunOutcome = "failed") -> RunResult:
    return RunResult(
        session_id="ses_1",
        exit_code=1,
        outcome=outcome,
        reason="exit_1",
        summary="",
        error=error,
        usage=RunUsage(),
        transcript_path=Path("transcript.zst"),
        stderr_tail="",
        duration_seconds=1.0,
        steps=1,
    )


def test_stop_reason_maps_provider_errors() -> None:
    guard = LoopGuard()
    assert run_stop_reason(_result("402 Payment Required"), guard) == "billing"
    assert run_stop_reason(_result("429 Too Many Requests"), guard) == "rate_limit"
    assert run_stop_reason(_result("exit_1"), guard) == "agent_failed"

    tripped = LoopGuard(GuardLimits(max_steps=1))
    tripped.observe({"type": "step_start"})
    assert run_stop_reason(_result("402 Payment Required"), tripped) == "billing"
    assert run_stop_reason(_result("exit_1"), tripped) == "steps"
