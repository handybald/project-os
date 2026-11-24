"""Provider adapter registry."""

from __future__ import annotations

from projectos.adapters.base import ProviderAdapter
from projectos.adapters.mock import MockAdapter
from projectos.adapters.providers import AntigravityAdapter, ClaudeAdapter, CodexAdapter
from projectos.exceptions import ConfigError

ADAPTERS: dict[str, type[ProviderAdapter]] = {
    "mock": MockAdapter,
    "codex": CodexAdapter,
    "claude": ClaudeAdapter,
    "antigravity": AntigravityAdapter,
}


def get_adapter(name: str) -> ProviderAdapter:
    try:
        return ADAPTERS[name]()
    except KeyError as exc:
        raise ConfigError(f"unknown provider {name!r}; known: {', '.join(ADAPTERS)}") from exc
