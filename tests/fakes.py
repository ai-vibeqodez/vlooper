"""Fake gh/git executables that record calls and return canned responses."""

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

_TOOL_TEMPLATE = """#!{python}
import json
import os
import sys
from pathlib import Path

NAME = {name}
home = Path(os.environ.get("HOME", "."))
argv = sys.argv[1:]
with (home / f"{{NAME}}-calls.jsonl").open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({{
        "argv": argv,
        "env": sorted(os.environ),
        "token": os.environ.get("GH_TOKEN"),
        "git_askpass": os.environ.get("GIT_ASKPASS"),
        "git_user": os.environ.get("VLOOPER_GIT_USER"),
        "gh_token_engineer": os.environ.get("GH_TOKEN_ENGINEER"),
    }}) + "\\n")
rules_path = home / f"{{NAME}}-responses.json"
rules = json.loads(rules_path.read_text())["rules"] if rules_path.exists() else []
for rule in rules:
    prefix = rule.get("args")
    if prefix is not None:
        if len(prefix) > len(argv) or not all(
            arg.startswith(expected) for arg, expected in zip(argv, prefix)
        ):
            continue
    token = rule.get("token")
    if token is not None and os.environ.get("GH_TOKEN") != token:
        continue
    stdout = rule.get("stdout", "")
    if not isinstance(stdout, str):
        stdout = json.dumps(stdout)
    sys.stdout.write(stdout)
    sys.stderr.write(rule.get("stderr", ""))
    sys.exit(int(rule.get("code", 0)))
sys.stderr.write(f"fake {{NAME}}: no rule for {{argv}}\\n")
sys.exit(2)
"""


class FakeTools:
    """Installs fake `gh`/`git` executables into a temporary PATH."""

    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.bin_dir = tmp_path / "bin"
        self.home.mkdir(parents=True, exist_ok=True)
        self.bin_dir.mkdir(parents=True, exist_ok=True)

    def add(self, name: str) -> None:
        script = self.bin_dir / name
        source = (
            _TOOL_TEMPLATE.replace("{python}", sys.executable)
            .replace("{name}", repr(name))
            .replace("{{", "{")
            .replace("}}", "}")
        )
        script.write_text(source, encoding="utf-8")
        script.chmod(0o755)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("PATH", f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
        for name in ("GH_TOKEN", "GH_TOKEN_ENGINEER", "VLOOPER_GIT_USER"):
            monkeypatch.delenv(name, raising=False)

    def set_rules(self, name: str, rules: list[dict[str, Any]]) -> None:
        (self.home / f"{name}-responses.json").write_text(
            json.dumps({"rules": rules}), encoding="utf-8"
        )

    def calls(self, name: str) -> list[dict[str, Any]]:
        path = self.home / f"{name}-calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
