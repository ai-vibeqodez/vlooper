"""Restricted environment passed to the OpenCode subprocess."""

from collections.abc import Mapping

from vlooper.model_providers import MODEL_ENV_NAMES, is_api_key_env

_ENV_NAMES = frozenset({"PATH", "HOME", "LANG"})
_NETWORK_NAMES = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR"}
)
_ENV_PREFIXES = ("OPENCODE_", "XDG_")
_ALLOWED_NAMES = _ENV_NAMES | _NETWORK_NAMES


def opencode_env(source: Mapping[str, str], provider_env: Mapping[str, str]) -> dict[str, str]:
    """Keep only the contract environment plus explicitly provided model-provider values."""
    env = {
        name: value
        for name, value in source.items()
        if name.upper() in _ALLOWED_NAMES or name.startswith(_ENV_PREFIXES)
    }
    # The provider registry is the only source of this generated document.
    env.pop("OPENCODE_CONFIG_CONTENT", None)
    env.update(
        {
            name: value
            for name, value in provider_env.items()
            if name in MODEL_ENV_NAMES or is_api_key_env(name)
        }
    )
    return env
