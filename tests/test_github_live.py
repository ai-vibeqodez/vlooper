"""Live GitHub checks against the lab repository.

Skipped unless VLOOPER_LIVE_REPO is set. The tokens come from the operator's
environment and are never printed. Run them manually on the control machine.
"""

import asyncio
import os
import time
from pathlib import Path

import pytest

from vlooper.github.client import Gh, TokenRole
from vlooper.github.fork import _run_git, clone_fork, ensure_fork, push, start_branch
from vlooper.github.pr import create_draft_pr, find_pr
from vlooper.github.review import post_review

ORG = "ai-warevo"
BOT = "ai-vibeqodez"
EMAIL = "ai-vibeqodez@users.noreply.github.com"


def _repo() -> str:
    raw = os.environ.get("VLOOPER_LIVE_REPO", "")
    if not raw:
        pytest.skip("VLOOPER_LIVE_REPO is not set")
    return raw.split("/")[-1]


def _engineer_token() -> str:
    token = os.environ.get("GH_TOKEN_ENGINEER", "")
    if not token:
        pytest.skip("GH_TOKEN_ENGINEER is not set")
    return token


async def _git(args: list[str], workspace: Path, token: str) -> None:
    code, stdout, stderr = await _run_git(args, cwd=workspace, login=BOT, token=token)
    assert code == 0, stderr or stdout


async def _prepare_pr(repo: str, workspace: Path, token: str, branch: str) -> tuple[Gh, int]:
    gh = Gh(token, os.environ.get("GH_TOKEN_REVIEWER", ""))
    await ensure_fork(gh, repo, org=ORG, bot_login=BOT)
    await clone_fork(repo, workspace, org=ORG, bot_login=BOT, token=token)
    await start_branch(workspace, branch, "main", login=BOT, token=token)
    (workspace / "PHASE2_SMOKE.md").write_text(
        "# Phase 2 smoke\n\nAutomated fork/branch/draft-PR verification.\n", encoding="utf-8"
    )
    await _git(["add", "-A"], workspace, token)
    await _git(
        [
            "-c",
            f"user.name={BOT}",
            "-c",
            f"user.email={EMAIL}",
            "commit",
            "-m",
            "chore: phase 2 smoke",
        ],
        workspace,
        token,
    )
    await push(workspace, branch, login=BOT, token=token)
    pr = await create_draft_pr(
        gh,
        repo,
        ORG,
        base="main",
        branch=branch,
        bot_login=BOT,
        title="Phase 2 smoke: fork, branch and draft PR",
        body="Automated verification for PLAN Phase 2.",
        role=TokenRole.ENGINEER,
    )
    return gh, pr.number


def test_live_fork_branch_draft_pr(tmp_path: Path) -> None:
    repo = _repo()
    token = _engineer_token()
    branch = f"vlooper/phase2-smoke-{int(time.time())}"
    workspace = tmp_path / "workspace"

    async def scenario() -> None:
        gh, number = await _prepare_pr(repo, workspace, token, branch)
        again = await create_draft_pr(
            gh,
            repo,
            ORG,
            base="main",
            branch=branch,
            bot_login=BOT,
            title="Phase 2 smoke: fork, branch and draft PR",
            body="Automated verification for PLAN Phase 2.",
            role=TokenRole.ENGINEER,
        )
        assert again.number == number
        found = await find_pr(gh, repo, ORG, branch, BOT)
        assert found is not None and found.number == number

    asyncio.run(scenario())


def test_live_reviewer_posts_review(tmp_path: Path) -> None:
    repo = _repo()
    token = _engineer_token()
    reviewer_token = os.environ.get("GH_TOKEN_REVIEWER", "")
    if not reviewer_token:
        pytest.skip("GH_TOKEN_REVIEWER is not set")
    branch = f"vlooper/phase2-review-{int(time.time())}"
    workspace = tmp_path / "workspace"

    async def scenario() -> None:
        gh, number = await _prepare_pr(repo, workspace, token, branch)
        await post_review(
            gh,
            repo,
            ORG,
            number,
            "request_changes",
            "Phase 2 live smoke review from senior-architect.",
        )

    asyncio.run(scenario())
