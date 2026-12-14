import asyncio
from pathlib import Path

from tests.fake_opencode import write_fake_opencode
from tests.opencode_support import make_runner, read_transcript, step_start, wait_until
from vlooper.agent.guard import GuardLimits, GuardReason, LoopGuard


def test_guard_trip_aborts_process(tmp_path: Path) -> None:
    async def scenario() -> None:
        fake_log = tmp_path / "fake.json"
        binary = write_fake_opencode(
            tmp_path / "opencode",
            [step_start(), step_start()],
            log_path=fake_log,
            delay=0.01,
            stay_alive=True,
        )
        guard = LoopGuard(GuardLimits(max_steps=2))
        result = await make_runner(tmp_path, binary).run(
            task_id=1,
            run_id=2,
            title="t",
            prompt="p",
            model="deepseek/deepseek-flash#high",
            cwd=tmp_path,
            guard=guard,
        )
        assert guard.trip is not None
        assert guard.trip is GuardReason.STEPS
        assert result.outcome == "interrupted"
        assert result.reason == "steps"
        assert result.exit_code < 0
        assert read_transcript(result.transcript_path).count("step_start") == 2

    asyncio.run(scenario())


def test_cancel_aborts_process(tmp_path: Path) -> None:
    async def scenario() -> None:
        fake_log = tmp_path / "fake.json"
        binary = write_fake_opencode(
            tmp_path / "opencode",
            [step_start()],
            log_path=fake_log,
            stay_alive=True,
        )
        cancel = asyncio.Event()
        runner = make_runner(tmp_path, binary, abort_grace_seconds=0.5)
        task = asyncio.create_task(
            runner.run(
                task_id=1,
                run_id=2,
                title="t",
                prompt="p",
                model="deepseek/deepseek-flash#high",
                cwd=tmp_path,
                cancel=cancel,
            )
        )
        await wait_until(fake_log)
        cancel.set()
        result = await asyncio.wait_for(task, timeout=5)
        assert result.outcome == "interrupted"
        assert result.reason == "cancelled"
        assert result.exit_code < 0

    asyncio.run(scenario())


def test_guard_kills_process_that_ignores_sigterm(tmp_path: Path) -> None:
    async def scenario() -> None:
        fake_log = tmp_path / "fake.json"
        binary = write_fake_opencode(
            tmp_path / "opencode",
            [step_start()],
            log_path=fake_log,
            stay_alive=True,
            ignore_term=True,
        )
        guard = LoopGuard(GuardLimits(max_steps=1))
        result = await make_runner(tmp_path, binary, abort_grace_seconds=0.1).run(
            task_id=1,
            run_id=2,
            title="t",
            prompt="p",
            model="deepseek/deepseek-flash#high",
            cwd=tmp_path,
            guard=guard,
        )
        assert result.outcome == "interrupted"
        assert result.reason == "steps"
        assert result.exit_code == -9
        assert result.duration_seconds < 3

    asyncio.run(scenario())


def test_file_progress_guard_generation_aborts(tmp_path: Path) -> None:
    async def scenario() -> None:
        fake_log = tmp_path / "fake.json"
        binary = write_fake_opencode(
            tmp_path / "opencode",
            [step_start()],
            log_path=fake_log,
            stay_alive=True,
        )
        guard = LoopGuard(
            GuardLimits(
                max_minutes=100,
                max_minutes_without_progress=0.002,
                max_steps=100,
                max_steps_without_progress=100,
            )
        )

        async def progress() -> str:
            return "same"

        result = await make_runner(tmp_path, binary).run(
            task_id=1,
            run_id=2,
            title="t",
            prompt="p",
            model="deepseek/deepseek-flash#high",
            cwd=tmp_path,
            guard=guard,
            progress=progress,
        )
        assert result.outcome == "interrupted"
        assert result.reason == "no_file_progress"

    asyncio.run(scenario())
