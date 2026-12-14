import asyncio
import os
import time
from pathlib import Path

import pytest

from tests.pipeline_support import REPO, _settings
from vlooper.db import create_pool, insert_task
from vlooper.github.client import Gh
from vlooper.maintenance import Maintenance, prune_logs
from vlooper.models import State
from vlooper.telegram.control import Control


def _age(path: Path, when: float) -> None:
    os.utime(path, (when, when))


def test_prune_logs_keeps_recent_and_active(tmp_path: Path) -> None:
    root = tmp_path / "logs"
    now = time.time()
    old = now - 8 * 86400
    for task_id in (1, 2, 3):
        directory = root / str(task_id)
        directory.mkdir(parents=True)
        transcript = directory / "1.ndjson.zst"
        transcript.write_text("old", encoding="utf-8")
        _age(transcript, old)

    recent = root / "1" / "2.ndjson.zst"
    recent.write_text("new", encoding="utf-8")
    _age(recent, now)

    removed = prune_logs(root, protected={3}, now=now)
    assert not (root / "1" / "1.ndjson.zst").exists()
    assert recent.exists()
    assert not (root / "2").exists()
    assert (root / "3" / "1.ndjson.zst").exists()
    assert set(removed) == {
        root / "1" / "1.ndjson.zst",
        root / "2" / "1.ndjson.zst",
    }


def test_maintenance_prunes_workspaces_and_logs_for_inactive_tasks(
    tmp_path: Path, clean_db: str
) -> None:
    settings = _settings(clean_db, tmp_path)
    now = time.time()
    old = now - 8 * 86400

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            task = await insert_task(
                pool, repo=REPO, kind="issue", number=1, state=State.IMPLEMENTING
            )
            assert task is not None
            active_workspace = settings.workspace_dir / "demo--issue1"
            stale_workspace = settings.workspace_dir / "demo--issue2"
            for workspace in (active_workspace, stale_workspace):
                workspace.mkdir(parents=True)
                _age(workspace, old)
            for task_id in (task.id, task.id + 1):
                directory = settings.data_dir / "logs" / str(task_id)
                directory.mkdir(parents=True)
                transcript = directory / "1.ndjson.zst"
                transcript.write_text("old", encoding="utf-8")
                _age(transcript, old)

            maintenance = Maintenance(
                pool=pool,
                settings=settings,
                control=Control(),
                gh=Gh("engineer-token", "reviewer-token"),
            )
            workspaces, logs = await maintenance.prune(now=now)
            assert workspaces == [stale_workspace]
            assert active_workspace.exists()
            assert not stale_workspace.exists()
            assert {path.parent.name for path in logs} == {str(task.id + 1)}
            assert (settings.data_dir / "logs" / str(task.id) / "1.ndjson.zst").exists()
        finally:
            await pool.close()

    asyncio.run(scenario())


def test_disk_guard_blocks_alerts_once_and_recovers(
    tmp_path: Path, clean_db: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(clean_db, tmp_path)
    free = [4 * 1024**3]
    monkeypatch.setattr("vlooper.maintenance.disk_free_bytes", lambda _path: free[0])
    alerts: list[tuple[str, str]] = []

    async def alert(kind: str, text: str) -> None:
        alerts.append((kind, text))

    async def scenario() -> None:
        pool = await create_pool(clean_db)
        try:
            control = Control()
            maintenance = Maintenance(
                pool=pool,
                settings=settings,
                control=control,
                gh=Gh("engineer-token", "reviewer-token"),
                alert=alert,
                min_free_gib=5.0,
            )
            await maintenance.check_disk()
            assert control.blocked
            assert control.blocked_reason == "disk_low"
            assert len(alerts) == 1
            await maintenance.check_disk()
            assert len(alerts) == 1

            control.resume()
            assert not control.blocked
            await maintenance.check_disk()
            assert control.blocked
            assert len(alerts) == 1

            free[0] = 6 * 1024**3
            await maintenance.check_disk()
            assert not control.blocked
        finally:
            await pool.close()

    asyncio.run(scenario())
