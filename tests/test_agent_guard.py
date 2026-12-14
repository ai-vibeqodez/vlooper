from typing import Any

from vlooper.agent.guard import GuardLimits, GuardReason, LoopGuard


def _step_start() -> dict[str, Any]:
    return {"type": "step_start", "part": {"type": "step-start"}}


def _tool_use(input_value: Any) -> dict[str, Any]:
    return {
        "type": "tool_use",
        "part": {"type": "tool", "tool": "bash", "state": {"input": input_value}},
    }


def _step_finish(tokens: dict[str, Any]) -> dict[str, Any]:
    return {"type": "step_finish", "part": {"type": "step-finish", "tokens": tokens}}


def test_wall_clock_trips_and_latches() -> None:
    guard = LoopGuard(GuardLimits(max_minutes=1), now=0.0)
    assert guard.check(now=59.9) is None
    trip = guard.check(now=60.0)
    assert trip is not None
    assert trip is GuardReason.WALL_CLOCK
    assert guard.check(now=1_000.0) == trip


def test_file_progress_guard_is_inactive_until_a_sample() -> None:
    guard = LoopGuard(
        GuardLimits(max_minutes=1_000, max_minutes_without_progress=1),
        now=0.0,
    )
    assert guard.check(now=120.0) is None
    assert guard.sample_progress("a", now=10.0) is None
    trip = guard.check(now=70.0)
    assert trip is not None
    assert trip is GuardReason.NO_FILE_PROGRESS


def test_changed_progress_resets_stall_clock() -> None:
    guard = LoopGuard(
        GuardLimits(max_minutes=1_000, max_minutes_without_progress=1),
        now=0.0,
    )
    assert guard.sample_progress("a", now=0.0) is None
    assert guard.sample_progress("b", now=30.0) is None
    assert guard.check(now=89.0) is None
    trip = guard.check(now=90.0)
    assert trip is not None
    assert trip is GuardReason.NO_FILE_PROGRESS


def test_total_steps_trips_at_the_limit() -> None:
    guard = LoopGuard(GuardLimits(max_steps=2), now=0.0)
    assert guard.observe(_step_start(), now=1.0) is None
    trip = guard.observe(_step_start(), now=2.0)
    assert trip is not None
    assert trip is GuardReason.STEPS


def test_steps_without_progress_reset_on_file_progress() -> None:
    guard = LoopGuard(
        GuardLimits(max_steps=10, max_steps_without_progress=2, max_minutes=1_000),
        now=0.0,
    )
    assert guard.sample_progress("a", now=0.0) is None
    assert guard.observe(_step_start(), now=1.0) is None
    assert guard.sample_progress("b", now=2.0) is None
    assert guard.observe(_step_start(), now=3.0) is None
    trip = guard.observe(_step_start(), now=4.0)
    assert trip is not None
    assert trip is GuardReason.STEPS_WITHOUT_PROGRESS


def test_repeated_tool_input_trips_only_after_identical_run() -> None:
    guard = LoopGuard(GuardLimits(max_repeated_tool_input=3), now=0.0)
    assert guard.observe(_tool_use({"command": "a"}), now=1.0) is None
    assert guard.observe(_tool_use({"command": "a"}), now=2.0) is None
    trip = guard.observe(_tool_use({"command": "a"}), now=3.0)
    assert trip is not None
    assert trip is GuardReason.REPEATED_TOOL_INPUT

    guard = LoopGuard(GuardLimits(max_repeated_tool_input=3), now=0.0)
    for command in ("a", "a", "b", "a"):
        assert guard.observe(_tool_use({"command": command}), now=1.0) is None


def test_token_ceiling_counts_all_token_buckets() -> None:
    guard = LoopGuard(GuardLimits(max_tokens=100), now=0.0)
    assert (
        guard.observe(
            _step_finish(
                {"input": 60, "output": 20, "reasoning": 10, "cache": {"read": 5, "write": 4}}
            ),
            now=1.0,
        )
        is None
    )
    trip = guard.observe(_step_finish({"input": 1}), now=2.0)
    assert trip is not None
    assert trip is GuardReason.TOKENS


def test_same_failure_twice_with_normalised_signature() -> None:
    guard = LoopGuard(GuardLimits(max_same_failure=2), now=0.0)
    assert guard.record_failure("pytest -q", "first failure line\nsecond") is None
    trip = guard.record_failure("pytest   -q", "first failure line\nother")
    assert trip is not None
    assert trip is GuardReason.SAME_FAILURE

    guard = LoopGuard(GuardLimits(max_same_failure=2), now=0.0)
    assert guard.record_failure("pytest -q", "first failure line") is None
    assert guard.record_failure("pytest -q", "different first line") is None
