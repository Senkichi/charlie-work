"""Billing variables are matched without regard to case or padding, on every OS."""

from __future__ import annotations

import pytest

from charlie_work.cloud_config import CloudConfig
from charlie_work.cloud_session import driver
from charlie_work.cloud_session.billing import BILLING_ENV, is_billing_variable, subscription_env
from charlie_work.config import ConfigError, build_config_from_data


def _spellings(name: str) -> list[str]:
    return [
        name,  # exact canonical spelling
        name.lower(),  # lowercase spelling
        name.title(),  # titlecase spelling
        f" {name}",  # leading-space padding
        f"{name} ",  # trailing-space padding
        f"\t{name.lower()} ",  # tab-and-space padding with lowercase spelling
    ]


# The rows are coverage-equal but not assertion-interchangeable. API-key and
# auth-token rows pin both billing names independently, while the six spellings
# pin exact case, lowercase, titlecase, leading whitespace, trailing whitespace,
# and tab-plus-space padding. The redundancy report's kept leading-space
# ANTHROPIC_API_KEY leaf does not exercise the other billing name or the other
# case/padding transformations. The rows remain separate leaves because deleting
# a parametrized leaf fails the collect-only gate (#1538) without the
# operator-applied exemption label.
BILLING_SPELLINGS = [spelling for name in BILLING_ENV for spelling in _spellings(name)]


# Keep every leaf: each row asserts recognition of one concrete spelling of one
# billing variable, while the report's kept leaf covers only leading-space
# ANTHROPIC_API_KEY.
@pytest.mark.parametrize("name", BILLING_SPELLINGS)
def test_a_billing_variable_is_recognised_in_any_spelling(name: str) -> None:
    assert is_billing_variable(name) is True


@pytest.mark.parametrize("name", ["FIRE_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY_2", ""])
def test_other_names_are_not_billing_variables(name: str) -> None:
    assert is_billing_variable(name) is False


def test_subscription_env_drops_a_billing_key_in_any_spelling() -> None:
    env = {
        "PATH": "p",
        "anthropic_api_key": "k",
        "Anthropic_Auth_Token": "t",
        " ANTHROPIC_API_KEY": "u",
        "FIRE_TOKEN": "f",
    }
    assert subscription_env(env) == {"PATH": "p", "FIRE_TOKEN": "f"}


def test_the_driver_exports_the_same_billing_names() -> None:
    assert driver.BILLING_ENV is BILLING_ENV
    assert driver.subscription_env is subscription_env


# Keep every leaf: each row asserts fire_token_env rejection for one concrete
# spelling of one billing variable, including spellings the report's kept
# leading-space ANTHROPIC_API_KEY leaf does not exercise.
@pytest.mark.parametrize("name", BILLING_SPELLINGS)
def test_a_billing_variable_cannot_hold_the_fire_token(name: str) -> None:
    with pytest.raises(ValueError, match="(?i)fire_token_env must not be anthropic_"):
        CloudConfig(fire_token_env=name)


# Keep every leaf: each row asserts worker_env rejection for one concrete
# spelling of one billing variable, including spellings the report's kept
# leading-space ANTHROPIC_API_KEY leaf does not exercise.
@pytest.mark.parametrize("name", BILLING_SPELLINGS)
def test_a_billing_variable_cannot_be_set_through_worker_env(name: str) -> None:
    with pytest.raises(ValueError, match="worker_env must not set"):
        CloudConfig(worker_env={"PATH": "p", name: "k"})


@pytest.mark.parametrize(
    "name", ["ANTHROPIC_API_KEY", "anthropic_auth_token", " Anthropic_Api_Key "]
)
def test_a_billing_fire_token_variable_is_rejected_at_config_load(name: str) -> None:
    with pytest.raises(ConfigError, match="(?i)fire_token_env must not be anthropic_"):
        build_config_from_data({"cloud": {"fire_token_env": name}})


def test_a_billing_worker_env_key_is_rejected_at_config_load() -> None:
    with pytest.raises(ConfigError, match="worker_env must not set"):
        build_config_from_data({"cloud": {"worker_env": {"anthropic_api_key": "k"}}})


def test_ordinary_names_are_accepted() -> None:
    config = CloudConfig(
        fire_token_env="FIRE_TOKEN", worker_env={"PYTEST_XDIST_AUTO_NUM_WORKERS": "2"}
    )
    assert config.fire_token_env == "FIRE_TOKEN"
    assert config.worker_env == {"PYTEST_XDIST_AUTO_NUM_WORKERS": "2"}
