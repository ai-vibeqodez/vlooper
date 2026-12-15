"""GitHub review and ready/draft operations."""

from typing import Literal

from vlooper.github.client import Gh, TokenRole

ReviewVerdict = Literal["approve", "request_changes"]


async def post_review(
    gh: Gh,
    repo: str,
    org: str,
    number: int,
    verdict: ReviewVerdict,
    body: str,
    *,
    role: TokenRole = TokenRole.REVIEWER,
) -> None:
    flag = "--approve" if verdict == "approve" else "--request-changes"
    await gh.run(
        [
            "pr",
            "review",
            str(number),
            "--repo",
            f"{org}/{repo}",
            flag,
            "--body",
            body,
        ],
        role=role,
    )


async def mark_ready(
    gh: Gh,
    repo: str,
    org: str,
    number: int,
    *,
    role: TokenRole = TokenRole.ENGINEER,
) -> None:
    await gh.run(["pr", "ready", str(number), "--repo", f"{org}/{repo}"], role=role)


async def mark_draft(
    gh: Gh,
    repo: str,
    org: str,
    number: int,
    *,
    role: TokenRole = TokenRole.ENGINEER,
) -> None:
    await gh.run(["pr", "ready", str(number), "--repo", f"{org}/{repo}", "--undo"], role=role)


async def review_ids_by(
    gh: Gh,
    repo: str,
    org: str,
    number: int,
    login: str,
    *,
    role: TokenRole = TokenRole.REVIEWER,
) -> list[int]:
    """Return the REST ids of all reviews on the pull request authored by login."""
    reviews = await gh.api_all(f"repos/{org}/{repo}/pulls/{number}/reviews", role=role)
    ids: list[int] = []
    for review in reviews:
        user = review.get("user")
        author = str(user.get("login") or "") if isinstance(user, dict) else ""
        if author == login and isinstance(review.get("id"), int):
            ids.append(int(review["id"]))
    return ids
