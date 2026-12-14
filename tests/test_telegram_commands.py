import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from aiogram.dispatcher.middlewares.user_context import EVENT_CONTEXT_KEY, EventContext
from aiogram.types import Chat, Message, TelegramObject, User

from tests.fakes import FakeTools
from tests.pipeline_support import _settings
from vlooper.agent.transcript import Transcript
from vlooper.config import ReposConfig, Settings
from vlooper.db import create_pool, finish_run, insert_task, kv_get, start_run
from vlooper.github.client import Gh
from vlooper.github.scanner import Scanner
from vlooper.models import RunUsage, State
from vlooper.telegram.bot import AllowListMiddleware
from vlooper.telegram.commands import Commands
from vlooper.telegram.control import Control


def _commands(pool: asyncpg.Pool, settings: Settings, gh: Gh, control: Control) -> Commands:
    repos = ReposConfig(org="ai-warevo", exclude=["vpsqa"])
    scanner = Scanner(
        pool,
        gh,
        repos,
        whitelist=settings.author_whitelist,
        bot_login=settings.bot_login,
    )
    return Commands(
        pool=pool,
        settings=settings,
        gh=gh,
        scanner=scanner,
        control=control,
    )


def test_allowlist_drops_other_users_and_chats() -> None:
    middleware = AllowListMiddleware(frozenset({1}), chat_id=10)
    calls: list[str] = []
    owner = User(id=1, is_bot=False, first_name="Owner")
    intruder = User(id=999, is_bot=False, first_name="Someone")
    chat = Chat(id=10, type="private")
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=chat,
        from_user=owner,
        text="hello",
    )

    async def handler(event: TelegramObject, data: dict[str, Any]) -> str:
        calls.append("handled")
        return "ok"

    async def scenario() -> None:
        allowed = EventContext(user=owner, chat=chat)
        assert await middleware(handler, message, {EVENT_CONTEXT_KEY: allowed}) == "ok"
        assert calls == ["handled"]
        denied_user = EventContext(user=intruder, chat=chat)
        assert await middleware(handler, message, {EVENT_CONTEXT_KEY: denied_user}) is None
        assert calls == ["handled"]
        denied_chat = EventContext(user=owner, chat=Chat(id=11, type="private"))
        assert await middleware(handler, message, {EVENT_CONTEXT_KEY: denied_chat}) is None
        assert calls == ["handled"]

    asyncio.run(scenario())


def test_new_repo_picker_creates_assigned_issue_and_queues_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules(
        "gh",
        [
            {
                "args": ["repo", "list"],
                "stdout": [
                    {"name": "demo", "isArchived": False},
                    {"name": "vpsqa", "isArchived": False},
                ],
            },
            {
                "args": ["issue", "create"],
                "stdout": "https://github.com/ai-warevo/demo/issues/42\n",
            },
        ],
    )
    settings = _settings(clean_db, tmp_path)

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            gh = Gh("engineer-test-token", "reviewer-test-token")
            control = Control()
            commands = _commands(pool, settings, gh, control)
            replies = await commands.handle_message(7, "/new")
            assert replies[0].keyboard is not None
            buttons = [button.text for row in replies[0].keyboard.inline_keyboard for button in row]
            assert buttons == ["demo"]
            selected = await commands.handle_callback(7, "new:demo")
            assert "Send the task text" in selected[0].text
            created = await commands.handle_message(7, "Fix the parser\nIt fails on empty input.")
            assert "issues/42" in created[0].text
            assert "Queued as task #" in created[0].text
            row = await pool.fetchrow("SELECT * FROM tasks")
            assert row is not None
            assert row["repo"] == "demo"
            assert row["kind"] == "issue"
            assert row["number"] == 42
            assert row["state"] == "NEW"
            status = await commands.handle_message(7, "/status")
            assert "State: NEW" in status[0].text
            assert "demo issue #42" in status[0].text
        finally:
            await pool.close()

    asyncio.run(scenario())
    create = next(
        call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["issue", "create"]
    )
    assert create[create.index("--assignee") + 1] == "ai-vibeqodez"
    assert create[create.index("--title") + 1] == "Fix the parser"
    assert "It fails on empty input." in create[create.index("--body") + 1]


def test_stop_retry_and_hint_commands(clean_db: str, tmp_path: Path) -> None:
    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo="demo", kind="issue", number=1, state=State.STOPPED)
            assert task is not None
            await pool.execute(
                """
                UPDATE tasks
                SET fix_rounds = 2, review_rounds = 1, last_error = 'steps'
                WHERE id = $1
                """,
                task.id,
            )
            control = Control()
            settings = _settings(clean_db, tmp_path)
            gh = Gh("engineer-test-token", "reviewer-test-token")
            commands = _commands(pool, settings, gh, control)
            cancel = control.begin(task.id)
            stopped = await commands.handle_message(1, f"/stop {task.id}")
            assert cancel.is_set()
            assert "Stopping task" in stopped[0].text
            control.end(task.id)
            idle = await commands.handle_message(1, "/stop")
            assert "No task is running" in idle[0].text

            retried = await commands.handle_message(
                1, f"/retry {task.id} Use the streaming parser."
            )
            assert "requeued" in retried[0].text
            requeued = await pool.fetchrow("SELECT * FROM tasks WHERE id = $1", task.id)
            assert requeued is not None
            assert requeued["state"] == "NEW"
            assert requeued["fix_rounds"] == 0
            assert requeued["review_rounds"] == 0
            assert requeued["last_error"] is None
            assert await kv_get(pool, f"hint:{task.id}") == ["Use the streaming parser."]
            not_retried = await commands.handle_message(1, f"/retry {task.id}")
            assert "was not retried" in not_retried[0].text
            hinted = await commands.handle_message(1, f"/hint {task.id} Keep the API stable")
            assert "Hint added" in hinted[0].text
            assert await kv_get(pool, f"hint:{task.id}") == [
                "Use the streaming parser.",
                "Keep the API stable",
            ]

            paused = await commands.handle_message(1, "/pause")
            assert control.paused
            assert "paused" in paused[0].text
            resumed = await commands.handle_message(1, "/resume")
            assert not control.paused
            assert "resumed" in resumed[0].text
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_retry_without_an_id_uses_the_latest_task(clean_db: str, tmp_path: Path) -> None:
    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            first = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert first is not None
            second = await insert_task(
                pool, repo="demo", kind="issue", number=2, state=State.FAILED
            )
            assert second is not None
            control = Control()
            commands = _commands(
                pool,
                _settings(clean_db, tmp_path),
                Gh("engineer-test-token", "reviewer-test-token"),
                control,
            )
            replies = await commands.handle_message(1, "/retry retry with tests")
            assert f"Task #{second.id} requeued" in replies[0].text
            row = await pool.fetchrow("SELECT * FROM tasks WHERE id = $1", second.id)
            assert row is not None and row["state"] == "NEW"
            assert await kv_get(pool, f"hint:{second.id}") == ["retry with tests"]
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_logs_command_sends_the_transcript_tail(tmp_path: Path, clean_db: str) -> None:
    async def scenario() -> str:
        pool = await create_pool(clean_db)
        try:
            settings = _settings(clean_db, tmp_path)
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None
            path = settings.data_dir / "logs" / str(task.id) / "1.ndjson.zst"
            transcript = Transcript(path)
            transcript.write(json.dumps({"type": "text", "part": {"text": "one"}}) + "\n")
            transcript.write(json.dumps({"type": "text", "part": {"text": "two"}}) + "\n")
            transcript.close()
            run_id = await start_run(
                pool,
                task.id,
                role="implement",
                model="deepseek/deepseek-flash#high",
                session_id="ses_test",
                prompt_hash="hash",
            )
            await finish_run(
                pool,
                run_id,
                outcome="completed",
                reason=None,
                model="deepseek/deepseek-flash#high",
                session_id="ses_test",
                usage=RunUsage(),
                log_path=str(path),
            )
            commands = _commands(
                pool,
                settings,
                Gh("engineer-test-token", "reviewer-test-token"),
                Control(),
            )
            replies = await commands.handle_message(1, f"/logs {task.id} 1")
            return "\n".join(reply.text for reply in replies)
        finally:
            await pool.close()

    text = asyncio.run(scenario())
    assert "Task #1" in text
    assert '"two"' in text
    assert '"one"' not in text
