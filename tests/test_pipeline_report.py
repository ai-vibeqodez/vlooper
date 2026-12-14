from pathlib import Path

from vlooper.pipeline.checks import CheckResult
from vlooper.pipeline.report import build_pr_body, describe_checks, sanitize_text


def test_sanitize_removes_secrets_paths_and_internal_urls() -> None:
    text = (
        "token ghp_abcdefghijklmnopqrstuvwxyz012345 "
        "/data/workspaces/demo--issue1/src/app.py "
        "http://127.0.0.1:8090/health "
        "/application"
    )
    cleaned = sanitize_text(text, data_dir=Path("/data"), workspace_dir=Path("/data/workspaces"))
    assert "ghp_" not in cleaned
    assert "/data/workspaces" not in cleaned
    assert "127.0.0.1" not in cleaned
    assert "http://" not in cleaned
    assert "/application" in cleaned


def test_pr_body_has_summary_checks_assumptions_and_stop_reason() -> None:
    failed = CheckResult("test.sh", 1, False, False, "boom", 0.1)
    body = build_pr_body(
        kind="issue",
        number=4,
        summary="Changed the parser.",
        checks=failed,
        stop_reason="fix_rounds",
    )
    assert "Closes #4" in body
    assert "Changed the parser." in body
    assert "Work in progress" in body
    assert "`fix_rounds`" in body
    assert "`test.sh` failed locally" in body
    assert "## Assumptions" in body
    assert describe_checks(None).startswith("No automated checks were found")
