"""Model provider registry loaded from providers.yaml."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_PROVIDER_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_API_KEY_ENV_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*_API_KEY$")
_API_PACKAGES = {
    "openai-completions": "@opencode/ai/providers/openai-compatible",
    "anthropic-messages": "@opencode/ai/providers/anthropic-compatible",
}
_PACKAGE_PREFIX = "@opencode/ai/providers/"
MODEL_ENV_NAMES = frozenset({"MODEL_DEFAULT", "OPENCODE_CONFIG_CONTENT"})


def is_api_key_env(name: str) -> bool:
    """Whether an environment variable name is an allowed provider key variable."""
    return bool(_API_KEY_ENV_PATTERN.fullmatch(name)) and not name.startswith("OPENCODE_")


class Provider(BaseModel):
    """One provider described in providers.yaml."""

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    api: Literal["openai-completions", "anthropic-messages"] | None = None
    base_url: str | None = None
    api_key_env: str
    package: str | None = None
    canonical: str | None = None
    models: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("display_name", "base_url", "package", "canonical")
    @classmethod
    def _clean_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("api_key_env")
    @classmethod
    def _check_api_key_env(cls, value: str) -> str:
        value = value.strip()
        if not is_api_key_env(value):
            raise ValueError(
                "api_key_env must look like PROVIDER_API_KEY and must not start with OPENCODE_"
            )
        return value

    @model_validator(mode="after")
    def _check_custom_provider(self) -> Self:
        if self.base_url is not None and not self.base_url.startswith(("http://", "https://")):
            raise ValueError("base_url must start with http:// or https://")
        custom = self.resolved_package is not None
        if custom:
            if self.base_url is None:
                raise ValueError("base_url is required when api or package is set")
            if not self.models:
                raise ValueError("models are required for a custom provider")
        elif self.base_url is not None:
            raise ValueError("base_url requires api or package")
        if self.package is not None and not self.package.startswith(_PACKAGE_PREFIX):
            raise ValueError(f"package must start with {_PACKAGE_PREFIX}")
        return self

    @property
    def resolved_package(self) -> str | None:
        if self.package is not None:
            return self.package
        if self.api is not None:
            return _API_PACKAGES[self.api]
        return None


class ModelProviders(BaseModel):
    """The complete model configuration: active models and provider definitions."""

    model_config = ConfigDict(extra="forbid")

    default_model: str = Field(min_length=1)
    escalated_model: str = Field(min_length=1)
    providers: dict[str, Provider] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_references(self) -> Self:
        for provider_id in self.providers:
            if not _PROVIDER_ID_PATTERN.fullmatch(provider_id):
                raise ValueError(f"Invalid provider id: {provider_id!r}")
        for field, model in (
            ("default_model", self.default_model),
            ("escalated_model", self.escalated_model),
        ):
            provider_id, model_id = _split_model(model)
            provider = self.providers.get(provider_id)
            if provider is None:
                raise ValueError(f"{field} references unknown provider {provider_id!r}")
            if provider.resolved_package is not None and model_id not in provider.models:
                raise ValueError(
                    f"{field} references undeclared model {model_id!r} of provider {provider_id!r}"
                )
        return self

    @property
    def active_provider_ids(self) -> frozenset[str]:
        return frozenset(
            {
                _split_model(self.default_model)[0],
                _split_model(self.escalated_model)[0],
            }
        )

    def active_env(self, environ: Mapping[str, str]) -> dict[str, str]:
        """Build the OpenCode environment: config, active model and active keys only."""
        env = {
            "MODEL_DEFAULT": self.default_model,
            "OPENCODE_CONFIG_CONTENT": self.opencode_config_json(),
        }
        for provider_id in self.active_provider_ids:
            provider = self.providers[provider_id]
            value = environ.get(provider.api_key_env, "").strip()
            if not value:
                raise ValueError(
                    f"{provider.api_key_env} is required for active provider {provider_id!r}"
                )
            env[provider.api_key_env] = value
        return env

    def opencode_config(self) -> dict[str, Any]:
        """The OpenCode provider fragment derived from this registry."""
        providers: dict[str, Any] = {}
        for provider_id, provider in self.providers.items():
            entry: dict[str, Any] = {"env": [provider.api_key_env]}
            if provider.display_name is not None:
                entry["name"] = provider.display_name
            package = provider.resolved_package
            if package is not None:
                entry["package"] = package
            if provider.base_url is not None:
                entry["settings"] = {"baseURL": provider.base_url}
            if provider.canonical is not None:
                entry["canonical"] = provider.canonical
            if provider.models:
                entry["models"] = provider.models
            providers[provider_id] = entry
        return {"providers": providers}

    def opencode_config_json(self) -> str:
        return json.dumps(self.opencode_config(), ensure_ascii=False, separators=(",", ":"))


def load_model_providers(path: Path) -> ModelProviders:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("providers.yaml must contain a mapping at the top level")
    return ModelProviders.model_validate(data)


def _split_model(value: str) -> tuple[str, str]:
    provider, separator, model = value.partition("/")
    if not separator or not provider or not model:
        raise ValueError("Model must be provider/model[#variant]")
    model_id = model.split("#", 1)[0]
    if not model_id:
        raise ValueError("Model id must not be empty")
    return provider, model_id
