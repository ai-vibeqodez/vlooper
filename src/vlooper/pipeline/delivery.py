"""Workspace preparation, commits, pushes, PR delivery and progress comments."""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg

from vlooper.agent.guard import GuardReason
from vlooper.config import ReposConfig, Settings
from vlooper.db import set_task_branch, set_task_pr
from vlooper.github.client import Gh, GhError
from vlooper.github.fork import (
    GitError,
    PushRejectedError,
    checkout_existing_branch,
    clone_fork,
    ensure_fork,
    fetch_upstream,
    push,
    rebase_onto_upstream,
    start_branch,
)
from vlooper.github.pr import comment_issue, comment_pr, create_draft_pr
from vlooper.models import Task
from vlooper.pipeline.checks import CheckResult, CheckSpec, detect_check
from vlooper.pipeline.report import build_pr_body, sanitize_text
from vlooper.pipeline.workspace import (
    branch_name,
    commit_all,
    commits_ahead,
    has_changes,
    workspace_path,
)

log = logging.getLogger(__name__)

_WIP_EMPTY_REASONS = {reason.value for reason in GuardReason} | {"fix_rounds", "cancelled"}


class NoChangesError(RuntimeError):
    """The implementer produced no committed change to open a PR for."""


@dataclass(frozen=True, slots=True)
class Details:
    title: str
    body: str
    default_branch: str
    branch: str


@dataclass(frozen=True, slots=True)
class Prepared:
    details: Details
    workspace: Path
    check: CheckSpec | None


class Delivery:
    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        settings: Settings,
        repos: ReposConfig,
        gh: Gh,
    ) -> None:
        self._pool = pool
        self._settings = settings
        self._repos = repos
        self._gh = gh
        self._token = settings.gh_token_engineer.get_secret_value()
        self._bot = settings.bot_login

    async def prepare(self, task: Task) -> Prepared:
        details = await self.details(task)
        if task.branch != details.branch:
            await set_task_branch(self._pool, task.id, details.branch)
        workspace = workspace_path(self._settings.workspace_dir, task.repo, task.kind, task.number)
        override = self._repos.overrides.get(task.repo)
        await ensure_fork(self._gh, task.repo, org=self._settings.org, bot_login=self._bot)
        await clone_fork(
            task.repo,
            workspace,
            org=self._settings.org,
            bot_login=self._bot,
            token=self._token,
        )
        found = await checkout_existing_branch(
            workspace, details.branch, login=self._bot, token=self._token
        )
        if not found:
            await start_branch(
                workspace,
                details.branch,
                details.default_branch,
                login=self._bot,
                token=self._token,
            )
        check = detect_check(
            workspace, override=override, default_timeout=self._settings.check_timeout
        )
        return Prepared(details=details, workspace=workspace, check=check)

    async def details(self, task: Task) -> Details:
        override = self._repos.overrides.get(task.repo)
        repo_arg = f"{self._settings.org}/{task.repo}"
        if task.kind == "issue":
            data: Any = await self._gh.run_json(
                [
                    "issue",
                    "view",
                    str(task.number),
                    "--repo",
                    repo_arg,
                    "--json",
                    "title,body",
                ]
            )
            if not isinstance(data, dict):
                raise GhError("gh issue view returned an unexpected payload")
            title = str(data.get("title") or f"Issue #{task.number}")
            default = override.default_branch if override and override.default_branch else None
            if default is None:
                default = await self._default_branch(task.repo)
            body = str(data.get("body") or "")
            branch = task.branch or branch_name(task.number, title)
        else:
            data = await self._gh.run_json(
                [
                    "pr",
                    "view",
                    str(task.number),
                    "--repo",
                    repo_arg,
                    "--json",
                    "title,body,headRefName,baseRefName",
                ]
            )
            if not isinstance(data, dict):
                raise GhError("gh pr view returned an unexpected payload")
            title = str(data.get("title") or f"Pull request #{task.number}")
            body = str(data.get("body") or "")
            default = str(data.get("baseRefName") or "main")
            if override and override.default_branch:
                default = override.default_branch
            branch = task.branch or str(data.get("headRefName") or "")
        if not branch:
            raise GhError(f"cannot determine the branch for task {task.id}")
        clean_title = self.safe(title).replace("\n", " ")
        return Details(
            title=clean_title or f"Task {task.number}",
            body=body,
            default_branch=default,
            branch=branch,
        )

    async def _default_branch(self, repo: str) -> str:
        data = await self._gh.run_json(
            ["repo", "view", f"{self._settings.org}/{repo}", "--json", "defaultBranchRef"]
        )
        if not isinstance(data, dict):
            raise GhError("gh repo view returned an unexpected payload")
        ref = data.get("defaultBranchRef")
        name = str(ref.get("name") or "") if isinstance(ref, dict) else ""
        if not name:
            raise GhError(f"no default branch for {repo}")
        return name

    async def push_and_open(
        self,
        task: Task,
        prepared: Prepared,
        summary: str,
        check: CheckResult | None,
    ) -> Task:
        workspace = prepared.workspace
        branch = task.branch or prepared.details.branch
        await commit_all(workspace, f"vlooper: {prepared.details.title}", bot_login=self._bot)
        await fetch_upstream(workspace, login=self._bot, token=self._token)
        base_ref = f"upstream/{prepared.details.default_branch}"
        if await commits_ahead(workspace, base_ref) == 0 and not await has_changes(workspace):
            raise NoChangesError
        await rebase_onto_upstream(
            workspace, prepared.details.default_branch, login=self._bot, token=self._token
        )
        force = branch.startswith("vlooper/")
        try:
            await push(workspace, branch, login=self._bot, token=self._token, force=force)
        except PushRejectedError:
            await rebase_onto_upstream(
                workspace, prepared.details.default_branch, login=self._bot, token=self._token
            )
            await push(workspace, branch, login=self._bot, token=self._token, force=force)
        return await self.ensure_draft_pr(
            task, prepared, summary, check, stop_reason=None, announce=True
        )

    async def push_wip(
        self,
        task: Task,
        prepared: Prepared,
        reason: str,
        summary: str,
        check: CheckResult | None,
    ) -> Task:
        workspace = prepared.workspace
        if not (workspace / ".git").is_dir():
            return task
        branch = task.branch or prepared.details.branch
        try:
            await fetch_upstream(workspace, login=self._bot, token=self._token)
        except GitError:
            log.exception("could not fetch upstream before WIP push", extra={"task_id": task.id})
        await commit_all(workspace, f"wip: {reason}", bot_login=self._bot)
        base_ref = f"upstream/{prepared.details.default_branch}"
        if await commits_ahead(workspace, base_ref) == 0:
            if reason not in _WIP_EMPTY_REASONS:
                return task
            await commit_all(workspace, f"wip: {reason}", bot_login=self._bot, allow_empty=True)
            if await commits_ahead(workspace, base_ref) == 0:
                return task
        await push(
            workspace,
            branch,
            login=self._bot,
            token=self._token,
            force=branch.startswith("vlooper/"),
        )
        return await self.ensure_draft_pr(
            task, prepared, summary, check, stop_reason=reason, announce=False
        )

    async def ensure_draft_pr(
        self,
        task: Task,
        prepared: Prepared,
        summary: str,
        check: CheckResult | None,
        *,
        stop_reason: str | None,
        announce: bool,
    ) -> Task:
        body = build_pr_body(
            kind=task.kind,
            number=task.number,
            summary=self.safe(summary),
            checks=check,
            stop_reason=stop_reason,
        )
        if task.pr_number is not None and task.kind != "issue":
            return task
        opened = task.pr_number is None
        pr = await create_draft_pr(
            self._gh,
            task.repo,
            self._settings.org,
            base=prepared.details.default_branch,
            branch=task.branch or prepared.details.branch,
            bot_login=self._bot,
            title=prepared.details.title,
            body=body,
        )
        task = await set_task_pr(self._pool, task.id, pr.number)
        if announce and opened:
            await self.comment(task, f"Opened draft PR #{pr.number}: {pr.url}")
        return task

    async def comment(self, task: Task, body: str, *, on_pr: bool = False) -> None:
        text = self.safe(body)
        try:
            if on_pr and task.pr_number is not None:
                await comment_pr(self._gh, task.repo, self._settings.org, task.pr_number, text)
            elif task.kind == "pr":
                await comment_pr(
                    self._gh,
                    task.repo,
                    self._settings.org,
                    task.pr_number or task.number,
                    text,
                )
            else:
                await comment_issue(self._gh, task.repo, self._settings.org, task.number, text)
        except Exception:
            log.exception("could not post progress comment", extra={"task_id": task.id})

    def safe(self, text: str) -> str:
        return sanitize_text(
            text,
            data_dir=self._settings.data_dir,
            workspace_dir=self._settings.workspace_dir,
        )
