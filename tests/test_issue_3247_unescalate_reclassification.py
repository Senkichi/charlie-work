"""Issue #3247: ``charlie unescalate`` is a durable operator decision at a head.

A reviewer that quotes the phrase "needs a human decision" in order to have it
removed trips the #1642 marker match. Before the fix, every release of the PR
ended with the verdict reclassified to ``blocked`` again, with no rework worker
ever started, until the head moved.
"""

from __future__ import annotations

from pathlib import Path

from _unescalate_fixtures import _app
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

_QUOTING_ITEM = "Correct the PR body: remove the 'needs a human decision' framing."
_HEAD = "sha-abc123"  # FakeGitHub's default headRefOid for PR #456


def _park_blocked(app: OrchestratorApp) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "blocked",
            "escalation_reason": "review_blocked",
            "reason_class": "judgment",
        }
        save_state(app.paths.state_file, state)


def _review(app: OrchestratorApp, item: str = _QUOTING_ITEM) -> str:
    result = app.record_review(
        456,
        "request_changes",
        summary="Rework needed.",
        required_changes=[item],
        verdict_provenance="fresh_llm_review",
    )
    assert result.ok is True, result.message
    return str(result.data["decision"])


def test_released_head_is_not_reparked_by_reclassification(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _park_blocked(app)
    assert app.unescalate(pr_number=456).ok is True

    assert _review(app) == "request_changes"

    state = load_state(app.paths.state_file)
    assert state["prs"]["456"]["status"] != "blocked"
    assert (123, app.config.labels.human_needed) not in app.gh.labels_added


def test_new_head_after_unescalate_is_evaluated_fresh(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _park_blocked(app)
    assert app.unescalate(pr_number=456).ok is True

    app.gh.prs[0]["headRefOid"] = "sha-new-commit"

    assert _review(app) == "blocked"


def test_never_released_pr_still_reclassifies(tmp_path: Path) -> None:
    app = _app(tmp_path)
    assert _review(app) == "blocked"


def test_reviewers_own_blocked_verdict_after_unescalate_still_parks(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _park_blocked(app)
    assert app.unescalate(pr_number=456).ok is True

    result = app.record_review(
        456,
        "blocked",
        summary="Needs a human decision on scope.",
        verdict_provenance="fresh_llm_review",
    )

    assert result.ok is True, result.message
    assert result.data["decision"] == "blocked"


def test_release_is_single_use_at_the_released_head(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _park_blocked(app)
    assert app.unescalate(pr_number=456).ok is True

    assert _review(app) == "request_changes"
    assert _review(app) == "blocked"


def test_non_review_blocked_unescalate_does_not_release(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _park_blocked(app)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"]["escalation_reason"] = "rework_budget"
        state["issues"]["123"]["escalation_reason"] = "rework_budget"
        save_state(app.paths.state_file, state)
    assert app.unescalate(pr_number=456).ok is True

    assert _review(app) == "blocked"
