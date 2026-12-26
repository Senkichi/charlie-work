from __future__ import annotations

from pathlib import Path

import yaml

CI_YML = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _load_ci_workflow() -> dict:
    assert CI_YML.exists(), f"ci.yml not found at {CI_YML}"
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))


def _tests_job() -> dict:
    workflow = _load_ci_workflow()
    tests_job = workflow.get("jobs", {}).get("Tests")
    assert tests_job is not None, "ci.yml has no 'Tests' job"
    return tests_job


def test_tests_job_has_no_job_level_concurrency_group() -> None:
    tests_job = _tests_job()
    concurrency = tests_job.get("concurrency")
    assert concurrency is None, (
        f"ci.yml Tests job carries a job-level concurrency block {concurrency!r} "
        "-- GitHub cancels the older PENDING job in a concurrency group whenever "
        "a newer one enters it, regardless of cancel-in-progress, so a shared "
        "group kills queued Tests jobs cross-branch (issue #1399). Bound "
        "concurrent Tests jobs with a runner label, not a concurrency group."
    )


def test_workflow_level_concurrency_is_per_ref() -> None:
    workflow = _load_ci_workflow()
    concurrency = workflow.get("concurrency")
    assert concurrency is not None, "ci.yml has no workflow-level concurrency block"
    group = concurrency.get("group", "")
    assert "${{ github.ref }}" in group, (
        f"ci.yml workflow-level concurrency group is {group!r}; it must include "
        "${{ github.ref }} so runs on different branches never share a group "
        "(issue #1399)"
    )


def test_tests_timeout_minutes_at_hosted_derived_bound() -> None:
    tests_job = _tests_job()
    timeout = tests_job.get("timeout-minutes")
    assert timeout is not None, "ci.yml Tests job has no timeout-minutes"
    assert timeout >= 29, (
        f"ci.yml Tests job timeout-minutes is {timeout}, expected >= 29 -- "
        "29 is the hosted-era bound re-derived in #2045 (36 completed Tests "
        "jobs, observed max 21.4 min; the issue's <=75%-of-cap acceptance "
        "bound makes ceil(21.4 / 0.75) = 29 the floor); tightening below it "
        "without re-deriving risks the #1434/#1254 cap-killed-PASSED-suite "
        "failure mode"
    )
    assert timeout <= 30, (
        f"ci.yml Tests job timeout-minutes is {timeout}, expected <= 30 -- "
        "the contention-era numbers (45/75) were bounds on a shared "
        "self-hosted box; on a dedicated hosted VM they only let a genuine "
        "hang burn longer before being killed (issue #1504)"
    )


def test_shard_job_has_no_job_level_concurrency_group() -> None:
    shard = _load_ci_workflow()["jobs"]["tests-shard"]
    assert shard.get("concurrency") is None
