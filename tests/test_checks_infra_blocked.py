from __future__ import annotations

from charlie_work.checks import is_infra_blocked_check
from charlie_work.config import InfraBlockedConfig


def test_infra_blocked_zero_step_job_classified() -> None:
    job = {"conclusion": "FAILURE", "steps": []}
    assert is_infra_blocked_check(job, [], InfraBlockedConfig()) is True


def test_infra_blocked_setup_only_steps_classified() -> None:
    job = {
        "conclusion": "FAILURE",
        "steps": [
            {"name": "Set up job", "conclusion": "SUCCESS"},
            {"name": "Checkout", "conclusion": "SUCCESS"},
        ],
    }
    assert is_infra_blocked_check(job, [], InfraBlockedConfig()) is True


def test_infra_blocked_budget_annotation_classified() -> None:
    job = {"conclusion": "FAILURE", "steps": [{"name": "Run tests", "conclusion": "FAILURE"}]}
    annotations = [
        {"message": "The job was not started because your spending limit needs to be increased."}
    ]
    assert is_infra_blocked_check(job, annotations, InfraBlockedConfig()) is True


def test_infra_blocked_instant_fail_no_steps_classified() -> None:
    job = {
        "conclusion": "FAILURE",
        "started_at": "2026-08-21T10:00:00Z",
        "completed_at": "2026-08-21T10:00:05Z",
    }
    assert is_infra_blocked_check(job, [], InfraBlockedConfig()) is True


def test_infra_blocked_missing_steps_key_no_timestamps_classified() -> None:
    job = {"conclusion": "FAILURE"}
    assert is_infra_blocked_check(job, [], InfraBlockedConfig()) is True
    assert (
        is_infra_blocked_check({"conclusion": "FAILURE", "steps": None}, [], InfraBlockedConfig())
        is True
    )


def test_infra_blocked_real_test_failure_not_classified() -> None:
    job = {
        "conclusion": "FAILURE",
        "steps": [
            {"name": "Set up job", "conclusion": "SUCCESS"},
            {"name": "Run tests", "conclusion": "FAILURE"},
        ],
    }
    assert is_infra_blocked_check(job, [], InfraBlockedConfig()) is False


def test_infra_blocked_non_failure_conclusion_not_classified() -> None:
    assert is_infra_blocked_check({"conclusion": "SUCCESS"}, [], InfraBlockedConfig()) is False
    assert is_infra_blocked_check({"conclusion": "CANCELLED"}, [], InfraBlockedConfig()) is False


def test_infra_blocked_disabled_config_not_classified() -> None:
    cfg = InfraBlockedConfig(enabled=False)
    job = {"conclusion": "FAILURE", "steps": []}
    assert is_infra_blocked_check(job, [], cfg) is False


def test_infra_blocked_custom_annotation_pattern() -> None:
    cfg = InfraBlockedConfig(annotation_patterns=("billing exhausted",))
    job = {"conclusion": "FAILURE", "steps": [{"name": "Run tests", "conclusion": "FAILURE"}]}
    annotations = [{"message": "Error: billing exhausted for this account"}]
    assert is_infra_blocked_check(job, annotations, cfg) is True


def test_infra_blocked_missing_steps_classifies_even_with_zero_instant_fail_threshold() -> None:
    cfg = InfraBlockedConfig(instant_fail_seconds=0)
    job = {
        "conclusion": "FAILURE",
        "started_at": "2026-08-21T10:00:00Z",
        "completed_at": "2026-08-21T10:00:03Z",
    }
    assert is_infra_blocked_check(job, [], cfg) is True
