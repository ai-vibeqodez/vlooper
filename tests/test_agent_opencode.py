import asyncio
import json
import os
from pathlib import Path

import pytest

from tests.fake_opencode import write_fake_opencode
from tests.opencode_support import (
    make_runner,
    read_transcript,
    step_finish,
    step_start,
    text_event,
    tool_use,
)
from vlooper.agent.opencode import build_argv
from vlooper.agent.provider import opencode_env


def test_build_argv_matches_contract() -> None:
    argv = build_argv(
        binary="opencode",
        title="Fix the bug",
        model="deepseek/deepseek-flash#high",
        agent="vlooper",
        session_id="ses_1",
        prompt="do the thing",
    )
    assert argv == [
        "opencode",
        "--standalone",
        "run",
        "--format",
        "json",
        "--auto",
        "--title",
        "Fix the bug",
        "-m",
        "deepseek/deepseek-flash#high",
        "--agent",
        "vlooper",
        "--session",
        "ses_1",
        "do the thing",
    ]


def test_opencode_env_keeps_only_contract_and_opencode_values() -> None:
    source = {
        "PATH": "/bin",
        "HOME": "/data",
        "LANG": "C.UTF-8",
        "DEEPSEEK_API_KEY": "old-key",
        "OPENCODE_X": "yes",
        "OPENCODE_CONFIG_CONTENT": "source-config",
        "HTTP_PROXY": "http://proxy:8080",
        "https_proxy": "http://proxy:8080",
        "SSL_CERT_FILE": "/etc/ssl/custom.pem",
        "GH_TOKEN_ENGINEER": "ghs_secret",
        "TG_BOT_TOKEN": "123:secret",
        "DB_DSN": "postgresql://u:p@h/db",
    }
    env = opencode_env(
        source,
        {
            "DEEPSEEK_API_KEY": "new-key",
            "TOKENPLAN_API_KEY": "tokenplan-key",
            "ZAI_API_KEY": "zai-key",
            "MODEL_DEFAULT": "tokenplan/deepseek-v4-pro",
            "OPENCODE_CONFIG_CONTENT": "trusted-config",
            "GH_TOKEN_ENGINEER": "must-not-leak",
        },
    )
    assert env == {
        "PATH": "/bin",
        "HOME": "/data",
        "LANG": "C.UTF-8",
        "DEEPSEEK_API_KEY": "new-key",
        "TOKENPLAN_API_KEY": "tokenplan-key",
        "ZAI_API_KEY": "zai-key",
        "MODEL_DEFAULT": "tokenplan/deepseek-v4-pro",
        "OPENCODE_CONFIG_CONTENT": "trusted-config",
        "OPENCODE_X": "yes",
        "HTTP_PROXY": "http://proxy:8080",
        "https_proxy": "http://proxy:8080",
        "SSL_CERT_FILE": "/etc/ssl/custom.pem",
    }


def test_run_completes_with_usage_transcript_and_filtered_env(tmp_path: Path) -> None:
    async def scenario() -> None:
        fake_log = tmp_path / "fake.json"
        secret = "sk-" + "a" * 20
        events = [
            step_start(),
            text_event(f"temporary {secret}"),
            tool_use({"command": "pytest -q"}),
            step_finish(
                cost=0.5,
                tokens={
                    "input": 10,
                    "output": 2,
                    "reasoning": 1,
                    "cache": {"read": 3, "write": 4},
                },
            ),
            step_start(),
            step_finish(cost=0.25, tokens={"input": 5, "output": 3, "reasoning": 0}),
            text_event("Final summary"),
        ]
        binary = write_fake_opencode(tmp_path / "opencode", events, log_path=fake_log)
        source_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(tmp_path),
            "LANG": "C.UTF-8",
            "DEEPSEEK_API_KEY": "old-key",
            "OPENCODE_CUSTOM": "yes",
            "HTTP_PROXY": "http://proxy:8080",
            "GH_TOKEN_ENGINEER": "ghs_secret",
            "GH_TOKEN_REVIEWER": "ghs_reviewer",
            "TG_BOT_TOKEN": "123:secret",
            "DB_DSN": "postgresql://u:p@h/db",
        }
        result = await make_runner(tmp_path, binary, env=source_env).run(
            task_id=42,
            run_id=7,
            title="Issue title",
            prompt="do the thing",
            model="deepseek/deepseek-flash#high",
            cwd=tmp_path,
            session_id="ses_known",
        )

        assert result.outcome == "completed"
        assert result.reason is None
        assert result.exit_code == 0
        assert result.session_id == "ses_known"
        assert result.steps == 2
        assert result.summary == "Final summary"
        assert result.usage.cost_usd == pytest.approx(0.75)
        assert result.usage.input_tokens == 15
        assert result.usage.output_tokens == 5
        assert result.usage.reasoning_tokens == 1
        assert result.usage.cache_read_tokens == 3
        assert result.usage.cache_write_tokens == 4
        assert result.transcript_path == tmp_path / "data" / "logs" / "42" / "7.ndjson.zst"
        transcript = read_transcript(result.transcript_path)
        assert secret not in transcript
        assert "Final summary" in transcript
        assert len(transcript.splitlines()) == len(events)

        child = json.loads(fake_log.read_text(encoding="utf-8"))
        assert child["argv"][-1] == "do the thing"
        assert "--agent" in child["argv"]
        assert "vlooper" in child["argv"]
        assert "--session" in child["argv"]
        assert child["env"]["DEEPSEEK_API_KEY"] == "sk-child-test-key"
        assert child["env"]["OPENCODE_CUSTOM"] == "yes"
        assert child["env"]["HTTP_PROXY"] == "http://proxy:8080"
        assert child["env"]["PATH"] == source_env["PATH"]
        assert child["env"]["HOME"] == str(tmp_path)
        assert child["env"]["LANG"] == "C.UTF-8"
        for secret_name in (
            "GH_TOKEN_ENGINEER",
            "GH_TOKEN_REVIEWER",
            "TG_BOT_TOKEN",
            "DB_DSN",
        ):
            assert secret_name not in child["env"]

    asyncio.run(scenario())


def test_run_fails_on_provider_error_and_keeps_stderr_tail(tmp_path: Path) -> None:
    async def scenario() -> None:
        fake_log = tmp_path / "fake.json"
        events = [
            step_start(),
            {
                "type": "error",
                "error": {"type": "provider.no-route", "message": "Model unavailable"},
            },
        ]
        binary = write_fake_opencode(
            tmp_path / "opencode",
            events,
            log_path=fake_log,
            code=1,
            stderr="service text\n",
        )
        result = await make_runner(tmp_path, binary).run(
            task_id=1,
            run_id=2,
            title=None,
            prompt="do it",
            model="deepseek/deepseek-flash#high",
            cwd=tmp_path,
        )
        assert result.outcome == "failed"
        assert result.reason == "exit_1"
        assert result.error == "provider.no-route: Model unavailable"
        assert result.stderr_tail == "service text\n"
        assert result.summary == ""

    asyncio.run(scenario())
