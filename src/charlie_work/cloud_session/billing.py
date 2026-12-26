"""The environment variables that switch a ``claude`` command to pay-per-use billing.

A leaf module: no network or subprocess imports, so configuration can name the
rule without pulling in the driver.
"""

from __future__ import annotations

from collections.abc import Mapping

# Either variable makes the CLI bill a pay-per-use key instead of the
# subscription login, so no cloud command ever runs with them set.
BILLING_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

_BILLING_NAMES = frozenset(name.upper() for name in BILLING_ENV)


def is_billing_variable(name: str) -> bool:
    """Whether ``name`` is a billing variable, ignoring case and surrounding whitespace.

    Windows resolves environment names without regard to case, and a padded
    name in a command line or config value still reaches the same variable
    once trimmed, so the match is the same on every OS.
    """
    return name.strip().upper() in _BILLING_NAMES


def subscription_env(environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` without the variables that would switch billing to an API key."""
    return {key: value for key, value in environ.items() if not is_billing_variable(key)}
