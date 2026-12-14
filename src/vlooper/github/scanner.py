"""Polling scanner for the four trigger types."""

from typing import Any, cast
from urllib.parse import urlencode

import asyncpg

from vlooper.config import ReposConfig
from vlooper.db import (
    blocked_issue_tasks,
    insert_task,
    mark_comments_seen,
    seen_comment_ids,
    tasks_with_pr,
)
from vlooper.github.client import Gh, GhError
from vlooper.github.pr import comment_pr
from vlooper.models import State, Task, Trigger


def _obj(value: Any) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _login(obj: Any) -> str:
    return str(obj.get("login") or "") if isinstance(obj, dict) else ""


def _values(items: Any, key: str) -> set[str]:
    if not isinstance(items, list):
        return set()
    return {str(item.get(key) or "") for item in items if isinstance(item, dict)}


class Scanner:
    """Turns GitHub state into tasks and feedback triggers.

    T1/T3 insert a task row (idempotent by identity) and are returned once. T2/T4
    triggers are returned until the caller confirms handling with mark_seen(), so a
    crash between detection and processing cannot lose feedback.
    """

    def __init__(
        self,
        pool: asyncpg.Pool,
        gh: Gh,
        repos: ReposConfig,
        *,
        whitelist: frozenset[str],
        bot_login: str,
    ) -> None:
        self._pool = pool
        self._gh = gh
        self._repos = repos
        self._whitelist = whitelist
        self._bot_login = bot_login

    async def scan(self) -> list[Trigger]:
        triggers: list[Trigger] = []
        tasks_by_pr: dict[tuple[str, int], Task] = {
            (task.repo, task.pr_number): task
            for task in await tasks_with_pr(self._pool)
            if task.pr_number is not None
        }
        for repo in await self._list_repos():
            triggers.extend(await self._scan_issues(repo))
            prs = await self._api_all(f"repos/{self._repos.org}/{repo}/pulls", {"state": "open"})
            triggers.extend(await self._scan_pr_work(repo, prs, tasks_by_pr))
            triggers.extend(await self._scan_pr_feedback(repo, prs, tasks_by_pr))
        for task in await blocked_issue_tasks(self._pool):
            if self._repos.is_excluded(task.repo):
                continue
            triggers.extend(await self._scan_blocked_issue(task))
        return triggers

    async def mark_seen(self, trigger: Trigger) -> None:
        if trigger.comment_id is not None:
            await mark_comments_seen(self._pool, trigger.task_id, [trigger.comment_id])

    async def _list_repos(self) -> list[str]:
        data = await self._gh.run_json(
            ["repo", "list", self._repos.org, "--limit", "200", "--json", "name,isArchived"]
        )
        if not isinstance(data, list):
            raise GhError("gh repo list returned an unexpected payload")
        repos: list[str] = []
        for item in data:
            if not isinstance(item, dict) or item.get("isArchived"):
                continue
            name = str(item["name"])
            if not self._repos.is_excluded(name):
                repos.append(name)
        return repos

    async def _api_all(self, path: str, params: dict[str, str]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for page in range(1, 51):
            query = urlencode({**params, "per_page": "100", "page": str(page)})
            data = await self._gh.run_json(["api", f"{path}?{query}"])
            if not isinstance(data, list):
                raise GhError(f"gh api {path} returned an unexpected payload")
            items.extend(item for item in data if isinstance(item, dict))
            if len(data) < 100:
                return items
        raise GhError(f"gh api {path} exceeded 50 pages")

    async def _scan_issues(self, repo: str) -> list[Trigger]:
        items = await self._api_all(
            f"repos/{self._repos.org}/{repo}/issues",
            {"state": "open", "assignee": self._bot_login},
        )
        triggers: list[Trigger] = []
        for item in items:
            if item.get("pull_request") or item.get("locked"):
                continue
            author = _login(item.get("user"))
            if author not in self._whitelist:
                continue
            if self._bot_login not in _values(item.get("assignees"), "login"):
                continue
            if "vlooper:skip" in _values(item.get("labels"), "name"):
                continue
            number = int(item["number"])
            task = await insert_task(self._pool, repo=repo, kind="issue", number=number)
            if task is not None:
                triggers.append(
                    Trigger(
                        source="T1",
                        repo=repo,
                        kind="issue",
                        number=number,
                        task_id=task.id,
                        author=author,
                    )
                )
        return triggers

    async def _scan_pr_work(
        self,
        repo: str,
        prs: list[dict[str, Any]],
        tasks_by_pr: dict[tuple[str, int], Task],
    ) -> list[Trigger]:
        triggers: list[Trigger] = []
        for pr in prs:
            if pr.get("locked"):
                continue
            author = _login(pr.get("user"))
            if author not in self._whitelist:
                continue
            if self._bot_login not in _values(pr.get("assignees"), "login"):
                continue
            if "vlooper:skip" in _values(pr.get("labels"), "name"):
                continue
            number = int(pr["number"])
            if (repo, number) in tasks_by_pr:
                continue
            head = _obj(pr.get("head"))
            head_repo = _obj(head.get("repo"))
            head_owner = _login(head_repo.get("owner"))
            head_name = str(head_repo.get("name") or "")
            head_ref = str(head.get("ref") or "")
            if head_owner != self._bot_login or head_name != repo:
                task = await insert_task(
                    self._pool,
                    repo=repo,
                    kind="pr",
                    number=number,
                    state=State.SKIPPED,
                    branch=head_ref or None,
                    pr_number=number,
                )
                if task is not None:
                    await comment_pr(
                        self._gh,
                        repo,
                        self._repos.org,
                        number,
                        "vLooper can only work on branches pushed to "
                        f"{self._bot_login}/{repo}; this pull request's head repository "
                        "is different, so no work will be done here.",
                    )
                continue
            task = await insert_task(
                self._pool,
                repo=repo,
                kind="pr",
                number=number,
                branch=head_ref or None,
                pr_number=number,
            )
            if task is not None:
                triggers.append(
                    Trigger(
                        source="T3",
                        repo=repo,
                        kind="pr",
                        number=number,
                        task_id=task.id,
                        author=author,
                    )
                )
        return triggers

    async def _scan_pr_feedback(
        self,
        repo: str,
        prs: list[dict[str, Any]],
        tasks_by_pr: dict[tuple[str, int], Task],
    ) -> list[Trigger]:
        triggers: list[Trigger] = []
        for pr in prs:
            number = int(pr["number"])
            task = tasks_by_pr.get((repo, number))
            if task is None:
                continue
            head = _obj(pr.get("head"))
            head_repo = _obj(head.get("repo"))
            if _login(head_repo.get("owner")) != self._bot_login or head_repo.get("name") != repo:
                continue
            seen = await seen_comment_ids(self._pool, task.id)
            events: list[tuple[int, str, str, str | None]] = []
            base = f"repos/{self._repos.org}/{repo}"
            for review in await self._api_all(f"{base}/pulls/{number}/reviews", {}):
                state = str(review.get("state") or "")
                if state == "PENDING":
                    continue
                events.append(
                    (
                        int(review["id"]),
                        _login(review.get("user")),
                        str(review.get("body") or ""),
                        state,
                    )
                )
            for comment in await self._api_all(f"{base}/pulls/{number}/comments", {}):
                events.append(
                    (
                        int(comment["id"]),
                        _login(comment.get("user")),
                        str(comment.get("body") or ""),
                        None,
                    )
                )
            for comment in await self._api_all(f"{base}/issues/{number}/comments", {}):
                events.append(
                    (
                        int(comment["id"]),
                        _login(comment.get("user")),
                        str(comment.get("body") or ""),
                        None,
                    )
                )
            for event_id, author, body, review_state in sorted(events):
                if event_id in seen:
                    continue
                if author not in self._whitelist or author == self._bot_login:
                    continue
                triggers.append(
                    Trigger(
                        source="T2",
                        repo=repo,
                        kind=task.kind,
                        number=task.number,
                        task_id=task.id,
                        author=author,
                        comment_id=event_id,
                        body=body,
                        review_state=review_state,
                    )
                )
        return triggers

    async def _scan_blocked_issue(self, task: Task) -> list[Trigger]:
        base = f"repos/{self._repos.org}/{task.repo}"
        comments = await self._api_all(f"{base}/issues/{task.number}/comments", {})
        seen = await seen_comment_ids(self._pool, task.id)
        triggers: list[Trigger] = []
        for comment in sorted(comments, key=lambda item: int(item["id"])):
            comment_id = int(comment["id"])
            author = _login(comment.get("user"))
            if comment_id in seen:
                continue
            if author not in self._whitelist or author == self._bot_login:
                continue
            triggers.append(
                Trigger(
                    source="T4",
                    repo=task.repo,
                    kind="issue",
                    number=task.number,
                    task_id=task.id,
                    author=author,
                    comment_id=comment_id,
                    body=str(comment.get("body") or ""),
                )
            )
        return triggers
