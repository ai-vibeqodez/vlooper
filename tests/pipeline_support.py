"""Local git repositories and a scripted OpenCode binary for pipeline tests."""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from pydantic import SecretStr

from tests.fakes import FakeTools
from tests.opencode_support import step_finish, step_start, text_event
from vlooper.agent.opencode import OpenCodeRunner
from vlooper.config import ReposConfig, Settings
from vlooper.github.client import Gh
from vlooper.pipeline.task import AlertCallback, BlockCallback, StatusCallback, TaskPipeline


def run_git(args: list[str], cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def init_git_repos(
    tmp_path: Path, workspace: Path, *, with_test_script: bool = True
) -> tuple[Path, Path]:
    """Create bare upstream/fork and a clone at the task workspace; return both remotes."""
    upstream = tmp_path / "upstream.git"
    fork = tmp_path / "fork.git"
    seed = tmp_path / "seed"
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(upstream)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "clone", str(upstream), str(seed)],
        check=True,
        capture_output=True,
        text=True,
    )
    (seed / "README.md").write_text("# Demo\n", encoding="utf-8")
    if with_test_script:
        test_script = seed / "test.sh"
        test_script.write_text(
            "#!/bin/sh\nif [ ! -f done.txt ]; then echo 'done.txt missing'; exit 1; fi\n"
            "echo 'checks passed'\n",
            encoding="utf-8",
        )
        test_script.chmod(0o755)
    run_git(["add", "-A"], seed)
    run_git(
        [
            "-c",
            "user.name=seed",
            "-c",
            "user.email=seed@example.com",
            "commit",
            "-m",
            "initial",
        ],
        seed,
    )
    run_git(["push", "origin", "main"], seed)
    subprocess.run(
        ["git", "clone", "--bare", str(upstream), str(fork)],
        check=True,
        capture_output=True,
        text=True,
    )
    workspace.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", str(fork), str(workspace)],
        check=True,
        capture_output=True,
        text=True,
    )
    run_git(["remote", "add", "upstream", str(upstream)], workspace)
    return upstream, fork


def write_pipeline_opencode(
    path: Path,
    *,
    log_path: Path,
    events: list[dict[str, Any]] | None = None,
    responses: list[list[dict[str, Any]]] | None = None,
    write_after: int = 0,
    dirty_calls: tuple[int, ...] = (),
    exit_codes: tuple[int, ...] = (0,),
) -> Path:
    """Fake OpenCode with scripted events per invocation.

    ``events`` is a single script; ``responses`` scripts consecutive invocations and reuses
    the last one after that. Invocations after ``write_after`` create done.txt; invocations
    in ``dirty_calls`` create an untracked file to simulate a reviewer violation.
    """
    if responses is None:
        if events is None:
            raise ValueError("events or responses is required")
        responses = [events]
    count_path = log_path.with_suffix(".count")
    source = f"""#!{sys.executable}
import json
import sys
from pathlib import Path

responses = {responses!r}
exit_codes = {exit_codes!r}
# JSON booleans in repr are valid Python constants.
log_path = Path({str(log_path)!r})
count_path = Path({str(count_path)!r})
argv = sys.argv[1:]
with log_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(argv) + "\\n")
count = int(count_path.read_text()) if count_path.exists() else 0
count += 1
count_path.write_text(str(count))
if count in {dirty_calls!r}:
    Path("reviewer_dirt.txt").write_text("dirty\\n", encoding="utf-8")
if count > {write_after!r}:
    Path("done.txt").write_text("done\\n", encoding="utf-8")
for event in responses[min(count - 1, len(responses) - 1)]:
    print(json.dumps(event), flush=True)
sys.exit(exit_codes[min(count - 1, len(exit_codes) - 1)])
"""
    path.write_text(source, encoding="utf-8")
    path.chmod(0o755)
    return path


def review_events(
    verdict: str = "approve",
    summary: str = "Looks good.",
    *,
    blocking: tuple[str, ...] = (),
    nits: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    answer = json.dumps(
        {
            "verdict": verdict,
            "summary": summary,
            "blocking": list(blocking),
            "nits": list(nits),
        }
    )
    return [
        step_start(),
        text_event(answer),
        step_finish(cost=0.05, tokens={"input": 20, "output": 10}),
    ]


BOT = "ai-vibeqodez"
ORG = "ai-warevo"
REPO = "demo"
TITLE = "Fix the parser"
BRANCH = "vlooper/1-fix-the-parser"
PR_BRANCH = "vlooper/7-fix"
PR_URL = "https://github.com/ai-warevo/demo/pull/7\n"


def _settings(
    dsn: str, tmp_path: Path, *, max_steps: int = 60, max_review_rounds: int = 3
) -> Settings:
    return Settings(
        db_dsn=dsn,
        gh_token_engineer=SecretStr("engineer-test-token"),
        gh_token_reviewer=SecretStr("reviewer-test-token"),
        tg_bot_token=SecretStr("telegram-test-token"),
        tg_allowed_user_ids="123",
        tg_chat_id=123,
        data_dir=tmp_path / "data",
        workspace_dir=tmp_path / "workspaces",
        check_timeout=10,
        poll_interval=1,
        max_steps=max_steps,
        max_review_rounds=max_review_rounds,
    )


def _rules(*, pr_comment: bool = False) -> list[dict[str, object]]:
    rules: list[dict[str, object]] = [
        {"args": ["repo", "view", f"{BOT}/{REPO}"], "stdout": {"name": REPO}},
        {
            "args": ["repo", "view", f"{ORG}/{REPO}"],
            "stdout": {"defaultBranchRef": {"name": "main"}},
        },
        {
            "args": ["issue", "view", "1"],
            "stdout": {"title": TITLE, "body": "The parser fails."},
        },
        {"args": ["pr", "list"], "stdout": []},
        {"args": ["pr", "create"], "stdout": PR_URL},
        {"args": ["pr", "review"], "stdout": ""},
        {"args": ["pr", "ready"], "stdout": ""},
        {
            "args": ["api", "repos/ai-warevo/demo/pulls/"],
            "stdout": [{"id": 501, "user": {"login": "senior-architect"}}],
        },
        {"args": ["api", "--method", "PATCH"], "stdout": ""},
        {"args": ["issue", "comment"], "stdout": ""},
    ]
    if pr_comment:
        rules.append({"args": ["pr", "comment"], "stdout": ""})
    return rules


def _events(summary: str) -> list[dict[str, object]]:
    return [
        step_start(),
        text_event(summary),
        step_finish(cost=0.1, tokens={"input": 10, "output": 5}),
    ]


def _tool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, pr_comment: bool = False
) -> FakeTools:
    tools = FakeTools(tmp_path)
    tools.add("gh")
    tools.install(monkeypatch)
    tools.set_rules("gh", _rules(pr_comment=pr_comment))
    return tools


def _pipeline(
    pool: asyncpg.Pool,
    settings: Settings,
    tmp_path: Path,
    *,
    events: list[dict[str, object]] | None = None,
    responses: list[list[dict[str, object]]] | None = None,
    write_after: int = 0,
    dirty_calls: tuple[int, ...] = (),
    exit_codes: tuple[int, ...] = (0,),
    notify: StatusCallback | None = None,
    alert: AlertCallback | None = None,
    block: BlockCallback | None = None,
    binary: Path | None = None,
) -> TaskPipeline:
    if binary is None:
        binary = write_pipeline_opencode(
            tmp_path / "opencode",
            log_path=tmp_path / "opencode.jsonl",
            events=events,
            responses=responses,
            write_after=write_after,
            dirty_calls=dirty_calls,
            exit_codes=exit_codes,
        )
    runner = OpenCodeRunner(
        data_dir=settings.data_dir,
        provider_env={"DEEPSEEK_API_KEY": "pipeline-test-key"},
        binary=str(binary),
        abort_grace_seconds=0.2,
        watch_interval=0.02,
    )
    return TaskPipeline(
        pool=pool,
        settings=settings,
        repos=ReposConfig(org=ORG, exclude=["vpsqa"]),
        gh=Gh("engineer-test-token", "reviewer-test-token"),
        runner=runner,
        model_default="deepseek/deepseek-flash#high",
        model_escalated="deepseek/deepseek-v4-pro#high",
        notify=notify,
        alert=alert,
        block=block,
    )


def _comment_bodies(tools: FakeTools, command: list[str]) -> list[str]:
    bodies: list[str] = []
    for call in tools.calls("gh"):
        if call["argv"][:2] == command:
            bodies.append(call["argv"][call["argv"].index("--body") + 1])
    return bodies


def _check_outputs(rows: list[asyncpg.Record]) -> list[str]:
    return [row["check_output"] or "" for row in rows]
