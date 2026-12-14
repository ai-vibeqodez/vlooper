"""Workspace branch, diff, commit and retention helpers."""

import asyncio
import hashlib
import re
import shutil
import time
import unicodedata
from pathlib import Path

from vlooper.github.client import base_env


class WorkspaceError(RuntimeError):
    pass


def _slug(title: str) -> str:
    ascii_title = (
        unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii").lower()
    )
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_title).strip("-")
    return slug[:40].rstrip("-") or "task"


def branch_name(number: int, title: str) -> str:
    return f"vlooper/{number}-{_slug(title)}"


def workspace_path(root: Path, repo: str, kind: str, number: int) -> Path:
    return root / f"{repo}--{kind}{number}"


async def _git(args: list[str], workspace: Path) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=workspace,
        env={**base_env(), "GIT_TERMINAL_PROMPT": "0"},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
    )


async def _checked_git(args: list[str], workspace: Path) -> str:
    code, stdout, stderr = await _git(args, workspace)
    if code != 0:
        raise WorkspaceError(f"git {' '.join(args[:2])} failed: {(stderr or stdout).strip()}")
    return stdout


async def has_changes(workspace: Path) -> bool:
    return bool((await _checked_git(["status", "--porcelain"], workspace)).strip())


async def discard_changes(workspace: Path) -> bool:
    """Drop uncommitted and untracked files; return whether anything was discarded."""
    if not await has_changes(workspace):
        return False
    await _checked_git(["reset", "--hard", "HEAD"], workspace)
    await _checked_git(["clean", "-fd"], workspace)
    return True


async def progress_state(workspace: Path) -> str:
    status = await _checked_git(["status", "--porcelain"], workspace)
    head = await _checked_git(["rev-parse", "HEAD"], workspace)
    digest = hashlib.sha256(f"{head}\n{status}".encode()).hexdigest()
    return digest


async def commit_all(
    workspace: Path, message: str, *, bot_login: str, allow_empty: bool = False
) -> bool:
    """Stage and commit everything; with allow_empty a clean tree gets an empty commit."""
    clean_message = message.replace("\x00", "").strip() or "vlooper change"
    if not await has_changes(workspace):
        if not allow_empty:
            return False
        await _checked_git(
            [
                "-c",
                f"user.name={bot_login}",
                "-c",
                f"user.email={bot_login}@users.noreply.github.com",
                "commit",
                "--allow-empty",
                "-m",
                clean_message,
            ],
            workspace,
        )
        return True
    await _checked_git(["add", "-A"], workspace)
    await _checked_git(
        [
            "-c",
            f"user.name={bot_login}",
            "-c",
            f"user.email={bot_login}@users.noreply.github.com",
            "commit",
            "-m",
            clean_message,
        ],
        workspace,
    )
    return True


async def diff(workspace: Path, base_ref: str) -> str:
    return await _checked_git(["diff", "--no-color", f"{base_ref}...HEAD"], workspace)


async def commits_ahead(workspace: Path, base_ref: str) -> int:
    output = await _checked_git(["rev-list", "--count", f"{base_ref}..HEAD"], workspace)
    return int(output.strip() or "0")


def prune_workspaces(
    root: Path,
    *,
    protected: set[Path],
    max_age_days: float = 7.0,
    max_count: int = 10,
    now: float | None = None,
) -> list[Path]:
    """Remove old and surplus workspaces, never touching a workspace still in use."""
    if not root.is_dir():
        return []
    current = time.time() if now is None else now
    protected_paths = {path.resolve() for path in protected}
    candidates = [
        path
        for path in root.iterdir()
        if path.is_dir() and not path.is_symlink() and path.resolve() not in protected_paths
    ]
    candidates.sort(key=lambda path: path.stat().st_mtime, reverse=True)

    removed: list[Path] = []
    remaining: list[Path] = []
    for path in candidates:
        too_old = current - path.stat().st_mtime > max_age_days * 86400
        if too_old or len(remaining) >= max_count:
            shutil.rmtree(path)
            removed.append(path)
        else:
            remaining.append(path)
    return removed
