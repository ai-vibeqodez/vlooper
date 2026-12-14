"""Check-command detection and bounded execution."""

import asyncio
import contextlib
import json
import os
import signal
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from vlooper.config import RepoOverride

_OUTPUT_TAIL = 8 * 1024
_KILL_GRACE = 10.0
_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "TMPDIR",
        "NO_COLOR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
    }
)


@dataclass(frozen=True, slots=True)
class CheckSpec:
    command: str
    timeout: int


@dataclass(frozen=True, slots=True)
class CheckResult:
    command: str
    exit_code: int
    passed: bool
    timed_out: bool
    output_tail: str
    duration_seconds: float


def _package_manager(workspace: Path, package: dict[str, Any]) -> str:
    declared = str(package.get("packageManager") or "")
    if (workspace / "pnpm-lock.yaml").is_file() or declared.startswith("pnpm@"):
        return "pnpm"
    return "npm"


def _package_check(workspace: Path, timeout: int) -> CheckSpec | None:
    package_path = workspace / "package.json"
    if not package_path.is_file():
        return None
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    scripts = package.get("scripts") if isinstance(package, dict) else None
    if not isinstance(scripts, dict):
        return None
    manager = _package_manager(workspace, package)
    if scripts.get("test"):
        return CheckSpec(f"{manager} test", timeout)
    for script in ("lint", "build"):
        if scripts.get(script):
            return CheckSpec(f"{manager} run {script}", timeout)
    return None


def detect_check(
    workspace: Path,
    *,
    override: RepoOverride | None,
    default_timeout: int,
) -> CheckSpec | None:
    timeout = (override.check_timeout if override else None) or default_timeout
    if override and override.test_command:
        return CheckSpec(override.test_command, timeout)
    if (workspace / "test.sh").is_file():
        return CheckSpec("./test.sh", timeout)
    if (workspace / "pyproject.toml").is_file():
        command = "uv run pytest" if (workspace / "uv.lock").is_file() else "pytest"
        return CheckSpec(command, timeout)
    package = _package_check(workspace, timeout)
    if package is not None:
        return package
    if (workspace / "go.mod").is_file():
        return CheckSpec("go test ./...", timeout)
    if (workspace / "Cargo.toml").is_file():
        return CheckSpec("cargo test", timeout)
    return None


def check_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    values = os.environ if source is None else source
    return {name: value for name, value in values.items() if name in _ENV_NAMES}


async def _drain_tail(stream: asyncio.StreamReader) -> str:
    data = bytearray()
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            return data.decode("utf-8", "replace").strip()
        data.extend(chunk)
        if len(data) > _OUTPUT_TAIL:
            del data[: len(data) - _OUTPUT_TAIL]


async def run_check(
    spec: CheckSpec,
    workspace: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> CheckResult:
    started = time.monotonic()
    try:
        proc = await asyncio.create_subprocess_shell(
            spec.command,
            cwd=workspace,
            env=check_env(env),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        return CheckResult(
            command=spec.command,
            exit_code=127,
            passed=False,
            timed_out=False,
            output_tail=f"cannot run check: {exc}",
            duration_seconds=time.monotonic() - started,
        )
    assert proc.stdout is not None
    drain = asyncio.create_task(_drain_tail(proc.stdout))
    timed_out = False
    try:
        await asyncio.wait_for(proc.wait(), timeout=spec.timeout)
    except TimeoutError:
        timed_out = True
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), timeout=_KILL_GRACE)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
    output = await drain
    return CheckResult(
        command=spec.command,
        exit_code=proc.returncode or 0,
        passed=proc.returncode == 0 and not timed_out,
        timed_out=timed_out,
        output_tail=output,
        duration_seconds=time.monotonic() - started,
    )
