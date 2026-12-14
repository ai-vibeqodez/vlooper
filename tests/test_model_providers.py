import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from vlooper.model_providers import ModelProviders, load_model_providers

_CONFIG = """
default_model: tokenplan/deepseek-v4-pro
escalated_model: tokenplan/deepseek-v4-pro
providers:
  deepseek:
    display_name: DeepSeek
    api_key_env: DEEPSEEK_API_KEY
  tokenplan:
    display_name: TokenPlan
    api: openai-completions
    base_url: https://tokenplan.su/v1
    api_key_env: TOKENPLAN_API_KEY
    models:
      deepseek-v4-pro:
        name: DeepSeek V4 Pro
  zai:
    display_name: Z.AI
    api: anthropic-messages
    base_url: https://api.z.ai/api/anthropic/v1
    api_key_env: ZAI_API_KEY
    canonical: zai-coding-plan
    package: "@opencode/ai/providers/zai-coding-plan/messages"
    models:
      glm-5.4:
        name: GLM-5.4
"""

_ENV = {
    "DEEPSEEK_API_KEY": "deepseek-secret",
    "TOKENPLAN_API_KEY": "tokenplan-secret",
    "ZAI_API_KEY": "zai-secret",
    "GH_TOKEN_ENGINEER": "github-secret",
    "DB_DSN": "postgresql://u:p@h/db",
}


def _load(tmp_path: Path) -> ModelProviders:
    path = tmp_path / "providers.yaml"
    path.write_text(_CONFIG, encoding="utf-8")
    return load_model_providers(path)


def test_provider_config_generates_normal_opencode_providers(tmp_path: Path) -> None:
    providers = _load(tmp_path)
    assert providers.active_provider_ids == {"tokenplan"}
    config = providers.opencode_config()
    assert set(config["providers"]) == {"deepseek", "tokenplan", "zai"}

    assert config["providers"]["deepseek"] == {
        "env": ["DEEPSEEK_API_KEY"],
        "name": "DeepSeek",
    }
    tokenplan = config["providers"]["tokenplan"]
    assert tokenplan["env"] == ["TOKENPLAN_API_KEY"]
    assert tokenplan["package"] == "@opencode/ai/providers/openai-compatible"
    assert tokenplan["settings"] == {"baseURL": "https://tokenplan.su/v1"}
    assert tokenplan["models"] == {"deepseek-v4-pro": {"name": "DeepSeek V4 Pro"}}
    zai = config["providers"]["zai"]
    assert zai["package"] == "@opencode/ai/providers/zai-coding-plan/messages"
    assert zai["canonical"] == "zai-coding-plan"
    assert zai["settings"] == {"baseURL": "https://api.z.ai/api/anthropic/v1"}


def test_active_env_contains_only_active_provider_keys(tmp_path: Path) -> None:
    providers = _load(tmp_path)
    env = providers.active_env(_ENV)
    assert env["MODEL_DEFAULT"] == "tokenplan/deepseek-v4-pro"
    assert env["TOKENPLAN_API_KEY"] == "tokenplan-secret"
    assert "DEEPSEEK_API_KEY" not in env
    assert "ZAI_API_KEY" not in env
    assert "GH_TOKEN_ENGINEER" not in env
    assert "DB_DSN" not in env
    content = env["OPENCODE_CONFIG_CONTENT"]
    assert "tokenplan-secret" not in content
    assert "deepseek-secret" not in content
    assert "zai-secret" not in content
    assert set(json.loads(content)["providers"]) == {"deepseek", "tokenplan", "zai"}


def test_active_keys_follow_default_and_escalated_models(tmp_path: Path) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text(
        _CONFIG.replace(
            "escalated_model: tokenplan/deepseek-v4-pro",
            "escalated_model: zai/glm-5.4",
        ),
        encoding="utf-8",
    )
    providers = load_model_providers(path)
    env = providers.active_env(_ENV)
    assert env["TOKENPLAN_API_KEY"] == "tokenplan-secret"
    assert env["ZAI_API_KEY"] == "zai-secret"
    assert "DEEPSEEK_API_KEY" not in env


def test_missing_active_provider_key_fails(tmp_path: Path) -> None:
    providers = _load(tmp_path)
    env = dict(_ENV)
    env.pop("TOKENPLAN_API_KEY")
    with pytest.raises(ValueError, match="TOKENPLAN_API_KEY"):
        providers.active_env(env)


@pytest.mark.parametrize("name", ["gh_token", "GH_TOKEN_ENGINEER", "MODEL_DEFAULT"])
def test_api_key_env_must_look_like_a_provider_key(tmp_path: Path, name: str) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text(_CONFIG.replace("TOKENPLAN_API_KEY", name), encoding="utf-8")
    with pytest.raises(ValidationError, match="api_key_env"):
        load_model_providers(path)


def test_unknown_provider_or_undeclared_model_fails(tmp_path: Path) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text(_CONFIG.replace("tokenplan/deepseek-v4-pro", "other/model"), encoding="utf-8")
    with pytest.raises(ValidationError, match="unknown provider"):
        load_model_providers(path)
    path.write_text(
        _CONFIG.replace("tokenplan/deepseek-v4-pro", "tokenplan/missing"),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="undeclared model"):
        load_model_providers(path)


def test_custom_provider_requires_base_url_and_models(tmp_path: Path) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text(
        _CONFIG.replace("    base_url: https://tokenplan.su/v1\n", ""),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="base_url"):
        load_model_providers(path)
    path.write_text(
        _CONFIG.replace("    models:\n      deepseek-v4-pro:\n        name: DeepSeek V4 Pro\n", ""),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="models"):
        load_model_providers(path)


def test_package_is_restricted_to_opencode_provider_packages(tmp_path: Path) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text(
        _CONFIG.replace(
            '"@opencode/ai/providers/zai-coding-plan/messages"',
            '"evil-package"',
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValidationError, match="package must start"):
        load_model_providers(path)


def test_shipped_provider_example_loads() -> None:
    path = Path(__file__).resolve().parents[1] / "deploy" / "providers.example.yaml"
    providers = load_model_providers(path)
    assert providers.default_model == "tokenplan/deepseek-v4-pro"
    assert providers.active_provider_ids == {"tokenplan"}
