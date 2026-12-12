"""The merge gate's Escalation writes the PR record through ``_escalate_issue``.

``_local_merge_error_escalate`` used to hand-write the PR record half
(``status`` and ``escalation_reason`` only) and pass a free-text
``merge_alert`` that ``_escalate_issue`` always overwrote with ``"OK"``.
It now passes ``pr_number=`` so the shared helper writes both halves, the
same way the Local path Rework cap Escalation already does.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from charlie_work.state import load_state_locked
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (  # noqa: E402
    _adopt_and_approve,
    _events_of_kind,
    _init_repo,
    _lane_app,
    _make_branch,
)


@pytest.fixture
def lane_repo() -> Path:
    """Real git repo under the system temp dir (``$GIT_DIR`` path headroom)."""
    return Path(tempfile.mkdtemp(prefix="cw-gate-esc-"))


@pytest.fixture
def approved(lane_repo: Path) -> OrchestratorApp:
    _init_repo(lane_repo)
    issues_dir = lane_repo / "docs" / "issues"
    head = _make_branch(lane_repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _lane_app(lane_repo, issues_dir)
    _adopt_and_approve(app, issues_dir, 7, "agent/issue-7-x", head)
    return app


@pytest.mark.parametrize("reason", ["local_merge_error", "local_merge_gate_infra_exhausted"])
def test_gate_escalation_writes_the_pr_record_through_the_helper(
    approved: OrchestratorApp, reason: str
) -> None:
    approved._local_merge_error_escalate(
        7, 7, "agent/issue-7-x", "suite runner could not start", reason=reason
    )

    state = load_state_locked(approved.paths.state_file)
    pr = state["prs"]["7"]
    assert pr["status"] == "escalated"
    assert pr["escalation_reason"] == reason
    assert pr["number"] == 7
    assert pr["issue_number"] == 7
    assert pr.get("escalation_reasons_seen") == [reason], (
        "the PR record half was hand-written instead of going through "
        "_escalate_issue(pr_number=...)"
    )

    issue = state["issues"]["7"]
    assert issue["status"] == "escalated"
    assert issue["escalation_reason"] == reason
    assert issue["merge_alert"] == "OK"

    failed = _events_of_kind(approved, "local_merge_failed")
    assert len(failed) == 1
    assert failed[0]["payload"]["reason"] == reason
    assert failed[0]["payload"]["detail"] == "suite runner could not start"
    assert failed[0]["payload"]["branch"] == "agent/issue-7-x"
