"""Fork, clone, branch, fetch, rebase and push operations."""

import asyncio
import os
import tempfile
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from vlooper.github.client import Gh, GhError, GhNotFoundError, TokenRole, base_env
from vlooper.logging import redact

_ASKPASS = """#!/bin/sh
case "$1" in
  Username*) printf '%s\\n' "$VLOOPER_GIT_USER" ;;
  *) printf '%s\\n' "$GH_TOKEN_ENGINEER" ;;
esac
"""


class GitError(RuntimeError):
    pass


class GitAuthError(GitError):
    pass


class PushRejectedError(GitError):
    pass


class RebaseConflictError(GitError):
    def __init__(self, files: list[str], detail: str) -> None:
        super().__init__(detail or "rebase conflict")
        self.files = files


@asynccontextmanager
async def _git_env(login: str, token: str) -> AsyncIterator[dict[str, str]]:
    fd, path = tempfile.mkstemp(prefix="vlooper-askpass-", suffix=".sh")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(_ASKPASS)
    os.chmod(path, 0o700)
    try:
        env = {
            **base_env(),
            "GIT_ASKPASS": path,
            "GIT_TERMINAL_PROMPT": "0",
            "VLOOPER_GIT_USER": login,
            "GH_TOKEN_ENGINEER": token,
        }
        yield env
    finally:
        with suppress(FileNotFoundError):
            os.unlink(path)


def _classify(result: tuple[int, str, str], args: Sequence[str]) -> GitError:
    _, stdout, stderr = result
    detail = redact((stderr or stdout).strip())
    lower = detail.lower()
    if any(
        marker in lower
        for marker in (
            "authentication failed",
            "could not read username",
            "permission denied",
            "invalid username or password",
            "terminal prompts disabled",
        )
    ):
        return GitAuthError(detail)
    if any(
        marker in lower
        for marker in (
            "rejected",
            "non-fast-forward",
            "failed to push some refs",
            "[remote rejected]",
            "fetch first",
        )
    ):
        return PushRejectedError(detail)
    return GitError(f"git {' '.join(args[:2])} failed: {detail}")


_GIT_TIMEOUT = 300.0


async def _run_git(
    args: Sequence[str],
    *,
    cwd: Path,
    login: str,
    token: str,
) -> tuple[int, str, str]:
    async with _git_env(login, token) as env:
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                *args,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise GitError(f"cannot execute git: {exc}") from exc
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=_GIT_TIMEOUT)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            raise GitError(f"git {' '.join(args[:2])} timed out after {_GIT_TIMEOUT}s") from None
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
    )


async def _checked_git(args: Sequence[str], *, cwd: Path, login: str, token: str) -> str:
    result = await _run_git(args, cwd=cwd, login=login, token=token)
    if result[0] != 0:
        raise _classify(result, args)
    return result[1]


async def ensure_fork(gh: Gh, repo: str, *, org: str, bot_login: str) -> None:
    try:
        await gh.run_text(
            ["repo", "view", f"{bot_login}/{repo}", "--json", "name"],
            role=TokenRole.ENGINEER,
        )
        return
    except GhNotFoundError:
        pass
    try:
        await gh.run_text(
            [
                "repo",
                "fork",
                f"{org}/{repo}",
                "--clone=false",
                "--default-branch-only",
            ],
            role=TokenRole.ENGINEER,
        )
    except GhError as exc:
        # A concurrent call may have created it between the check and the fork.
        if "already exists" not in str(exc).lower():
            raise


async def clone_fork(
    repo: str,
    workspace: Path,
    *,
    org: str,
    bot_login: str,
    token: str,
) -> None:
    if (workspace / ".git").is_dir():
        return
    workspace.parent.mkdir(parents=True, exist_ok=True)
    await _checked_git(
        ["clone", f"https://github.com/{bot_login}/{repo}.git", str(workspace)],
        cwd=workspace.parent,
        login=bot_login,
        token=token,
    )
    await _checked_git(
        ["remote", "add", "upstream", f"https://github.com/{org}/{repo}.git"],
        cwd=workspace,
        login=bot_login,
        token=token,
    )
    await fetch_upstream(workspace, login=bot_login, token=token)


async def fetch_upstream(workspace: Path, *, login: str, token: str) -> None:
    await _checked_git(["fetch", "upstream", "--prune"], cwd=workspace, login=login, token=token)


async def start_branch(
    workspace: Path,
    branch: str,
    default_branch: str,
    *,
    login: str,
    token: str,
) -> None:
    await fetch_upstream(workspace, login=login, token=token)
    await _checked_git(
        ["checkout", "-B", branch, f"upstream/{default_branch}"],
        cwd=workspace,
        login=login,
        token=token,
    )


async def checkout_existing_branch(
    workspace: Path,
    branch: str,
    *,
    login: str,
    token: str,
) -> bool:
    """Check out a task branch already present locally or in the fork; False if absent."""
    await _checked_git(["fetch", "origin", "--prune"], cwd=workspace, login=login, token=token)
    local = await _run_git(
        ["rev-parse", "--verify", f"refs/heads/{branch}"],
        cwd=workspace,
        login=login,
        token=token,
    )
    if local[0] == 0:
        await _checked_git(["checkout", branch], cwd=workspace, login=login, token=token)
        return True
    remote = await _run_git(
        ["rev-parse", "--verify", f"refs/remotes/origin/{branch}"],
        cwd=workspace,
        login=login,
        token=token,
    )
    if remote[0] != 0:
        return False
    await _checked_git(
        ["checkout", "-B", branch, f"origin/{branch}"],
        cwd=workspace,
        login=login,
        token=token,
    )
    return True


async def rebase_onto_upstream(
    workspace: Path, default_branch: str, *, login: str, token: str
) -> None:
    await fetch_upstream(workspace, login=login, token=token)
    result = await _run_git(
        ["rebase", f"upstream/{default_branch}"], cwd=workspace, login=login, token=token
    )
    if result[0] == 0:
        return
    conflicts_result = await _run_git(
        ["diff", "--name-only", "--diff-filter=U"], cwd=workspace, login=login, token=token
    )
    files = [line for line in conflicts_result[1].splitlines() if line.strip()]
    await _run_git(["rebase", "--abort"], cwd=workspace, login=login, token=token)
    detail = redact((result[2] or result[1]).strip())
    raise RebaseConflictError(files, detail or "rebase conflict")


async def push(
    workspace: Path,
    branch: str,
    *,
    login: str,
    token: str,
    force: bool = False,
) -> None:
    if force and not branch.startswith("vlooper/"):
        raise GitError("force-push is only allowed for vlooper/* branches")
    args = ["push", "origin", branch]
    if force:
        args.insert(1, "--force-with-lease")
    await _checked_git(args, cwd=workspace, login=login, token=token)
