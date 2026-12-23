from __future__ import annotations

from collections.abc import Mapping

BILLING_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

_BILLING_NAMES = frozenset(name.upper() for name in BILLING_ENV)


def is_billing_variable(name: str) -> bool:
    return name.strip().upper() in _BILLING_NAMES


def subscription_env(environ: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in environ.items() if not is_billing_variable(key)}
