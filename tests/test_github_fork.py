import asyncio
from pathlib import Path

import pytest

from tests.fakes import FakeTools
from vlooper.github.client import Gh
from vlooper.github.fork import (
    GitAuthError,
    GitError,
    PushRejectedError,
    RebaseConflictError,
    clone_fork,
    ensure_fork,
    push,
    rebase_onto_upstream,
)


def test_ensure_fork_creates_when_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules(
        "gh",
        [
            {
                "args": ["repo", "view"],
                "code": 1,
                "stderr": "GraphQL: Could not resolve to a Repository "
                "with the name 'ai-vibeqodez/demo'.",
            },
            {"args": ["repo", "fork"], "stdout": ""},
        ],
    )
    asyncio.run(
        ensure_fork(
            Gh("engineer-token", "reviewer-token"),
            "demo",
            org="ai-warevo",
            bot_login="ai-vibeqodez",
        )
    )
    fork_call = next(
        call["argv"] for call in tools.calls("gh") if call["argv"][:2] == ["repo", "fork"]
    )
    assert "--clone=false" in fork_call
    assert "--default-branch-only" in fork_call


def test_clone_uses_askpass_and_tokenless_urls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tools = FakeTools(tmp_path)
    tools.add("git")
    tools.install(monkeypatch)
    tools.set_rules(
        "git",
        [
            {"args": ["clone"], "stdout": ""},
            {"args": ["remote", "add"], "stdout": ""},
            {"args": ["fetch", "upstream"], "stdout": ""},
        ],
    )
    root = Path(str(tmp_path))
    workspace = root / "ws"
    workspace.mkdir()

    async def scenario() -> None:
        await clone_fork(
            "demo",
            workspace,
            org="ai-warevo",
            bot_login="ai-vibeqodez",
            token="git-secret-token",
        )

    asyncio.run(scenario())
    calls = tools.calls("git")
    joined = [" ".join(call["argv"]) for call in calls]
    assert all("git-secret-token" not in line for line in joined)
    assert "https://github.com/ai-vibeqodez/demo.git" in calls[0]["argv"]
    assert "https://github.com/ai-warevo/demo.git" in calls[1]["argv"]
    assert calls[0]["git_user"] == "ai-vibeqodez"
    assert calls[0]["gh_token_engineer"] == "git-secret-token"
    assert calls[0]["git_askpass"] is not None
    assert not Path(calls[0]["git_askpass"]).exists()


def test_push_rejected_is_mapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("git")
    tools.install(monkeypatch)
    tools.set_rules(
        "git",
        [
            {
                "args": ["push"],
                "code": 1,
                "stderr": "! [rejected] vlooper/1-x -> vlooper/1-x (non-fast-forward)",
            }
        ],
    )
    workspace = Path(str(tmp_path)) / "ws"
    workspace.mkdir()
    with pytest.raises(PushRejectedError):
        asyncio.run(
            push(
                workspace,
                "vlooper/1-x",
                login="ai-vibeqodez",
                token="git-secret-token",
            )
        )


def test_force_push_only_for_vlooper_branch(tmp_path: Path) -> None:
    workspace = Path(str(tmp_path)) / "ws"
    workspace.mkdir()
    with pytest.raises(GitError, match="only allowed"):
        asyncio.run(push(workspace, "feature/x", login="ai-vibeqodez", token="t", force=True))


def test_rebase_conflict_reports_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("git")
    tools.install(monkeypatch)
    tools.set_rules(
        "git",
        [
            {"args": ["fetch", "upstream"], "stdout": ""},
            {"args": ["rebase", "--abort"], "stdout": ""},
            {
                "args": ["rebase"],
                "code": 1,
                "stderr": "CONFLICT (content): Merge conflict in app.py",
            },
            {"args": ["diff", "--name-only"], "stdout": "app.py\n"},
        ],
    )
    workspace = Path(str(tmp_path)) / "ws"
    workspace.mkdir()
    with pytest.raises(RebaseConflictError) as excinfo:
        asyncio.run(rebase_onto_upstream(workspace, "main", login="ai-vibeqodez", token="t"))
    assert excinfo.value.files == ["app.py"]


def test_push_auth_failure_is_mapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tools = FakeTools(tmp_path)
    tools.add("git")
    tools.install(monkeypatch)
    tools.set_rules(
        "git",
        [
            {
                "args": ["push"],
                "code": 1,
                "stderr": "fatal: Authentication failed for 'https://github.com/ai-warevo/demo.git/'",
            }
        ],
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with pytest.raises(GitAuthError):
        asyncio.run(push(workspace, "vlooper/1-x", login="ai-vibeqodez", token="git-secret-token"))
