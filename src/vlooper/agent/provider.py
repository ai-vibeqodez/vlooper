"""Restricted environment passed to the OpenCode subprocess."""

from collections.abc import Mapping

_ENV_NAMES = frozenset({"PATH", "HOME", "LANG"})
_NETWORK_NAMES = frozenset(
    {"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR"}
)
_ENV_PREFIXES = ("OPENCODE_", "XDG_")
_PROVIDER_ENV_NAMES = frozenset(
    {
        "MODEL_DEFAULT",
        "MODEL_ESCALATED",
        "MODEL_DEFAULT_ID",
        "MODEL_ESCALATED_ID",
        "MODEL_BASE_URL",
        "DEEPSEEK_API_KEY",
        "MODEL_API_KEY",
        "ZHIPU_API_KEY",
    }
)
_ALLOWED_NAMES = _ENV_NAMES | _NETWORK_NAMES


def opencode_env(source: Mapping[str, str], provider_env: Mapping[str, str]) -> dict[str, str]:
    """Keep only the contract environment plus explicitly provided model-provider values."""
    env = {
        name: value
        for name, value in source.items()
        if name.upper() in _ALLOWED_NAMES or name.startswith(_ENV_PREFIXES)
    }
    env.update({name: value for name, value in provider_env.items() if name in _PROVIDER_ENV_NAMES})
    return env
