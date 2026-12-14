import os
from pathlib import Path

from vlooper.pipeline.workspace import (
    branch_name,
    discard_changes,
    prune_workspaces,
    workspace_path,
)


def test_branch_name_is_ascii_bounded_and_falls_back() -> None:
    assert branch_name(7, "Fix the parser!") == "vlooper/7-fix-the-parser"
    long_name = branch_name(8, "A" * 100)
    assert long_name == "vlooper/8-" + "a" * 40
    assert branch_name(9, "Исправить парсер") == "vlooper/9-task"
    assert workspace_path(Path("/data/workspaces"), "demo", "issue", 7) == Path(
        "/data/workspaces/demo--issue7"
    )


def test_prune_keeps_protected_and_recent_workspaces(tmp_path: Path) -> None:
    now = 1_000_000_000.0
    keep_new = tmp_path / "keep-new"
    keep_old = tmp_path / "keep-old"
    surplus = tmp_path / "surplus"
    too_old = tmp_path / "too-old"
    protected = tmp_path / "protected-old"
    for path in (keep_new, keep_old, surplus, too_old, protected):
        path.mkdir()
    ages = {
        keep_new: 0,
        keep_old: 1,
        surplus: 2,
        too_old: 8,
        protected: 9,
    }
    for path, days in ages.items():
        stamp = now - days * 86400
        os.utime(path, (stamp, stamp))

    removed = prune_workspaces(
        tmp_path, protected={protected}, max_age_days=7, max_count=2, now=now
    )
    assert set(removed) == {surplus, too_old}
    assert keep_new.is_dir() and keep_old.is_dir() and protected.is_dir()


def test_discard_changes_removes_modified_and_untracked_files(tmp_path: Path) -> None:
    import asyncio
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "initial",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("new\n", encoding="utf-8")

    async def scenario() -> tuple[bool, bool]:
        first = await discard_changes(repo)
        second = await discard_changes(repo)
        return first, second

    first, second = asyncio.run(scenario())
    assert first is True and second is False
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "original\n"
    assert not (repo / "untracked.txt").exists()
