"""PR body and progress text: sanitised, generated without leaking host paths."""

import re
from pathlib import Path

from vlooper.logging import redact
from vlooper.pipeline.checks import CheckResult

_INTERNAL_URL = re.compile(
    r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|"
    r"[A-Za-z0-9.-]+\.internal)(?::\d+)?(?:/\S*)?",
    re.IGNORECASE,
)
_HOST_ROOT = re.compile(r"(?<![\w.-])/(?:app|opt/vpsqa)(?=/|$)(?:/[\w./-]*)?")


def sanitize_text(text: str, *, data_dir: Path, workspace_dir: Path) -> str:
    cleaned = redact(text.replace("\x00", ""))
    for root in (workspace_dir, data_dir):
        pattern = re.escape(str(root)) + r"(?=/|$)(?:/[\w./-]*)?"
        cleaned = re.sub(pattern, "<host>", cleaned)
    cleaned = _INTERNAL_URL.sub("<internal-url>", cleaned)
    return _HOST_ROOT.sub("<host>", cleaned)


def describe_checks(result: CheckResult | None) -> str:
    if result is None:
        return "No automated checks were found; the change is verified by the implementer only."
    if result.passed:
        suffix = " (timed out)" if result.timed_out else ""
        return f"`{result.command}` passed locally (exit {result.exit_code}){suffix}."
    suffix = " (timed out)" if result.timed_out else ""
    return f"`{result.command}` failed locally (exit {result.exit_code}){suffix}."


def build_pr_body(
    *,
    kind: str,
    number: int,
    summary: str,
    checks: CheckResult | None,
    stop_reason: str | None = None,
) -> str:
    changed = summary.strip() or "No summary was returned by the implementer."
    if stop_reason:
        changed = (
            f"Work in progress: vLooper stopped this task with reason `{stop_reason}`.\n\n{changed}"
        )
    link = f"Closes #{number}" if kind == "issue" else f"Updates pull request #{number}"
    assumptions = (
        "Any assumptions made by the implementer are recorded in the summary above; "
        "the orchestrator adds none."
    )
    return (
        f"{link}\n\n"
        f"## What changed\n\n{changed}\n\n"
        f"## How checked\n\n{describe_checks(checks)}\n\n"
        f"## Assumptions\n\n{assumptions}\n"
    )
