"""GitHub pull-request operations."""

import asyncio
import re
from dataclasses import dataclass
from typing import Any, cast

import asyncpg

from vlooper.db import kv_get, kv_set
from vlooper.github.client import (
    RETRY_ATTEMPTS,
    Gh,
    GhError,
    TokenRole,
    is_transient_error,
    retry_delay,
    retry_transient,
)


@dataclass(frozen=True, slots=True)
class PRInfo:
    number: int
    url: str
    state: str
    is_draft: bool
    head_ref: str
    head_owner: str


@dataclass(frozen=True, slots=True)
class PRStatus:
    state: str
    merged: bool
    head_oid: str | None
    review_decision: str
    has_checks: bool


def _pr_info(item: dict[str, Any]) -> PRInfo:
    owner = item.get("headRepositoryOwner")
    login = owner.get("login") if isinstance(owner, dict) else None
    return PRInfo(
        number=int(item["number"]),
        url=str(item["url"]),
        state=str(item["state"]),
        is_draft=bool(item["isDraft"]),
        head_ref=str(item["headRefName"]),
        head_owner=str(login or ""),
    )


async def list_open_prs(
    gh: Gh, repo: str, org: str, *, role: TokenRole = TokenRole.ENGINEER
) -> list[PRInfo]:
    data = await gh.run_json(
        [
            "pr",
            "list",
            "--repo",
            f"{org}/{repo}",
            "--state",
            "open",
            "--limit",
            "200",
            "--json",
            "number,url,state,isDraft,headRefName,headRepositoryOwner",
        ],
        role=role,
    )
    if not isinstance(data, list):
        raise GhError("gh pr list returned an unexpected payload")
    return [_pr_info(item) for item in data if isinstance(item, dict)]


async def find_pr(
    gh: Gh,
    repo: str,
    org: str,
    branch: str,
    bot_login: str,
    *,
    role: TokenRole = TokenRole.ENGINEER,
) -> PRInfo | None:
    for pr in await list_open_prs(gh, repo, org, role=role):
        if pr.head_ref == branch and pr.head_owner == bot_login:
            return pr
    return None


async def create_draft_pr(
    gh: Gh,
    repo: str,
    org: str,
    *,
    base: str,
    branch: str,
    bot_login: str,
    title: str,
    body: str,
    role: TokenRole = TokenRole.ENGINEER,
) -> PRInfo:
    """Find the branch's PR or create it; refresh an existing PR's title and body."""
    existing = await find_pr(gh, repo, org, branch, bot_login, role=role)
    if existing is not None:
        await update_pr(gh, repo, org, existing.number, title=title, body=body, role=role)
        return existing
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            output = await gh.run_text(
                [
                    "pr",
                    "create",
                    "--repo",
                    f"{org}/{repo}",
                    "--base",
                    base,
                    "--head",
                    f"{bot_login}:{branch}",
                    "--draft",
                    "--title",
                    title,
                    "--body",
                    body,
                ],
                role=role,
            )
        except GhError as exc:
            if attempt == RETRY_ATTEMPTS or not is_transient_error(exc):
                raise
            await asyncio.sleep(retry_delay(attempt))
            existing = await find_pr(gh, repo, org, branch, bot_login, role=role)
            if existing is not None:
                return existing
            continue
        match = re.search(r"https://github\.com/\S+/pull/(\d+)", output)
        if match is None:
            raise GhError("gh pr create did not print a pull request URL")
        return PRInfo(
            number=int(match.group(1)),
            url=match.group(0),
            state="OPEN",
            is_draft=True,
            head_ref=branch,
            head_owner=bot_login,
        )
    raise AssertionError("retry loop exhausted")


async def update_pr(
    gh: Gh,
    repo: str,
    org: str,
    number: int,
    *,
    title: str,
    body: str,
    role: TokenRole = TokenRole.ENGINEER,
) -> None:
    """Refresh an existing PR title/body (safe to retry: setting the same values is idempotent)."""

    async def edit() -> str:
        # REST avoids `gh pr edit`'s GraphQL query for deprecated projectCards.
        return await gh.run(
            [
                "api",
                "--method",
                "PATCH",
                f"repos/{org}/{repo}/pulls/{number}",
                "-f",
                f"title={title}",
                "-f",
                f"body={body}",
            ],
            role=role,
        )

    await retry_transient(edit)


async def comment_issue(
    gh: Gh,
    repo: str,
    org: str,
    number: int,
    body: str,
    *,
    role: TokenRole = TokenRole.ENGINEER,
) -> None:
    await gh.run(
        ["issue", "comment", str(number), "--repo", f"{org}/{repo}", "--body", body],
        role=role,
    )


async def comment_pr(
    gh: Gh,
    repo: str,
    org: str,
    number: int,
    body: str,
    *,
    role: TokenRole = TokenRole.ENGINEER,
) -> None:
    await gh.run(
        ["pr", "comment", str(number), "--repo", f"{org}/{repo}", "--body", body],
        role=role,
    )


async def pr_status(
    gh: Gh,
    repo: str,
    org: str,
    number: int,
    *,
    role: TokenRole = TokenRole.ENGINEER,
) -> PRStatus:
    data = await gh.run_json(
        [
            "pr",
            "view",
            str(number),
            "--repo",
            f"{org}/{repo}",
            "--json",
            "state,mergedAt,headRefOid,reviewDecision,statusCheckRollup",
        ],
        role=role,
    )
    if not isinstance(data, dict):
        raise GhError("gh pr view returned an unexpected payload")
    state = str(data.get("state", ""))
    return PRStatus(
        state=state,
        merged=state == "MERGED" or bool(data.get("mergedAt")),
        head_oid=cast(str | None, data.get("headRefOid")),
        review_decision=str(data.get("reviewDecision") or ""),
        has_checks=bool(data.get("statusCheckRollup")),
    )


async def preflight_ci(
    pool: asyncpg.Pool,
    gh: Gh,
    repo: str,
    org: str,
    pr_number: int,
    *,
    role: TokenRole = TokenRole.ENGINEER,
) -> bool:
    """Record once whether fork-PR checks appear; later rounds reuse the cached answer."""
    key = f"ci_available:{repo}"
    cached = await kv_get(pool, key)
    if isinstance(cached, bool):
        return cached
    available = (await pr_status(gh, repo, org, pr_number, role=role)).has_checks
    await kv_set(pool, key, available)
    return available
