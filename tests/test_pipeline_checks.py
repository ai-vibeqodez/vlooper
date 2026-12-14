import asyncio
import json
import os
from pathlib import Path

from vlooper.config import RepoOverride
from vlooper.pipeline.checks import CheckSpec, check_env, detect_check, run_check


def test_override_wins_and_keeps_its_timeout(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    (tmp_path / "test.sh").write_text("", encoding="utf-8")
    spec = detect_check(
        tmp_path,
        override=RepoOverride(test_command="make check", check_timeout=42),
        default_timeout=900,
    )
    assert spec == CheckSpec("make check", 42)


def test_detection_order(tmp_path: Path) -> None:
    (tmp_path / "test.sh").write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    assert detect_check(tmp_path, override=None, default_timeout=10) == CheckSpec("./test.sh", 10)
    (tmp_path / "test.sh").unlink()
    assert detect_check(tmp_path, override=None, default_timeout=10) == CheckSpec("pytest", 10)
    (tmp_path / "uv.lock").write_text("", encoding="utf-8")
    assert detect_check(tmp_path, override=None, default_timeout=10) == CheckSpec(
        "uv run pytest", 10
    )


def test_package_scripts_select_package_manager_and_lint(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest"}}), encoding="utf-8"
    )
    assert detect_check(tmp_path, override=None, default_timeout=10) == CheckSpec("npm test", 10)
    (tmp_path / "pnpm-lock.yaml").write_text("", encoding="utf-8")
    assert detect_check(tmp_path, override=None, default_timeout=10) == CheckSpec("pnpm test", 10)
    (tmp_path / "package.json").write_text(
        json.dumps({"scripts": {"lint": "eslint ."}}), encoding="utf-8"
    )
    assert detect_check(tmp_path, override=None, default_timeout=10) == CheckSpec(
        "pnpm run lint", 10
    )


def test_go_cargo_and_no_checks(tmp_path: Path) -> None:
    assert detect_check(tmp_path, override=None, default_timeout=10) is None
    (tmp_path / "go.mod").write_text("module demo\n", encoding="utf-8")
    assert detect_check(tmp_path, override=None, default_timeout=10) == CheckSpec(
        "go test ./...", 10
    )
    (tmp_path / "go.mod").unlink()
    (tmp_path / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
    assert detect_check(tmp_path, override=None, default_timeout=10) == CheckSpec("cargo test", 10)


def test_check_env_drops_credentials() -> None:
    env = check_env(
        {
            "PATH": "/bin",
            "HOME": "/home/test",
            "HTTP_PROXY": "http://proxy:8080",
            "GH_TOKEN": "ghp_secret",
            "GH_TOKEN_ENGINEER": "ghp_secret",
            "TG_BOT_TOKEN": "123:secret",
            "DB_DSN": "postgresql://user:password@db/db",
            "DEEPSEEK_API_KEY": "sk-secret",
        }
    )
    assert env == {
        "PATH": "/bin",
        "HOME": "/home/test",
        "HTTP_PROXY": "http://proxy:8080",
    }


def test_run_check_pass_fail_tail_and_timeout(tmp_path: Path) -> None:
    passed = asyncio.run(
        run_check(
            CheckSpec("printf ok", 5),
            tmp_path,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        )
    )
    assert passed.passed and passed.exit_code == 0 and "ok" in passed.output_tail

    failed = asyncio.run(
        run_check(
            CheckSpec("printf bad; exit 3", 5),
            tmp_path,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        )
    )
    assert not failed.passed and failed.exit_code == 3 and "bad" in failed.output_tail

    tail = asyncio.run(
        run_check(
            CheckSpec(
                "python3 -c \"print('x' * 20000)\"",
                5,
            ),
            tmp_path,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        )
    )
    assert len(tail.output_tail) <= 8192
    assert tail.output_tail.endswith("x")

    timed_out = asyncio.run(
        run_check(
            CheckSpec('python3 -c "import time; time.sleep(30)"', 1),
            tmp_path,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path)},
        )
    )
    assert timed_out.timed_out and not timed_out.passed
    assert timed_out.duration_seconds < 5
