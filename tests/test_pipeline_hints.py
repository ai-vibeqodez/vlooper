import asyncio
import json
from pathlib import Path

import pytest

from tests.pipeline_support import (
    _events,
    _pipeline,
    _settings,
    _tool,
    init_git_repos,
    review_events,
)
from vlooper.db import create_pool, insert_task, kv_get, kv_set
from vlooper.models import State


def test_owner_hint_reaches_the_next_agent_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clean_db: str
) -> None:
    _tool(tmp_path, monkeypatch)
    settings = _settings(clean_db, tmp_path)
    init_git_repos(tmp_path, settings.workspace_dir / "demo--issue1")

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(pool, repo="demo", kind="issue", number=1)
            assert task is not None
            await kv_set(pool, f"hint:{task.id}", ["Prefer the streaming parser."])
            pipeline = _pipeline(
                pool,
                settings,
                tmp_path,
                responses=[
                    _events("Implemented the parser fix."),
                    review_events(),
                ],
            )
            final = await pipeline.run(task.id)
            assert final.state is State.READY
            assert await kv_get(pool, f"hint:{task.id}") is None
        finally:
            await pool.close()

    asyncio.run(scenario())
    invocations = [
        json.loads(line)
        for line in (tmp_path / "opencode.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert "Prefer the streaming parser." in invocations[0][-1]
    assert "Prefer the streaming parser." in invocations[1][-1]
