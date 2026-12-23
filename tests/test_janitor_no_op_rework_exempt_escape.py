from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from _janitor_fixtures import _config, _green_checks, _green_pr

from charlie_work.config import OrchestratorConfig, TestAdequacyConfig
from charlie_work.janitor import (
    _calculate_patch_id,
    no_op_escape_needs_pr_commits,
    run_janitor,
)
from charlie_work.test_adequacy_exempt import newly_claimed_exempt_reason


def _adequacy_on_config() -> OrchestratorConfig:
    config = _config()
    return replace(config, test_adequacy=replace(config.test_adequacy, enabled=True))


def _commit(sha: str, message: str) -> dict:
    return {"sha": sha, "commit": {"message": message}}


def _body_sha256(body: str | None) -> str:
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


_NO_OP_DIFF = """\
diff --git a/test.txt b/test.txt
index 1234567..abcdef0 100644
--- a/test.txt
+++ b/test.txt
@@ -1,2 +1,2 @@
 line 1
-line 2
+line 2 modified
"""

_UNCHANGED_BODY = "Closes #123.\n\nTests: added unit tests for the search path."


def _no_op_pr_state(diff: str) -> dict:
    return {
        "decision": "request_changes",
        "reviewed_head_sha": "aaa111",
        "reviewed_patch_id": _calculate_patch_id(diff),
        "reviewed_body_sha256": _body_sha256(_UNCHANGED_BODY),
    }


def test_no_op_rework_exempt_trailer_commit_escapes_gate(tmp_path: Path) -> None:
    pr_state = _no_op_pr_state(_NO_OP_DIFF)
    pr = _green_pr(headRefOid="ccc333", body=_UNCHANGED_BODY)
    pr_commits = [
        _commit("aaa111", "feat: add feature without tests"),
        _commit("bbb222", "docs: progress note"),
        _commit(
            "ccc333",
            "chore: claim test-adequacy exemption\n\nTest-exempt: pure refactor, no behavior change",
        ),
    ]

    verdict = run_janitor(
        pr,
        _green_checks(),
        _adequacy_on_config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=_NO_OP_DIFF,
        review_decision=pr_state,
        pr_commits=pr_commits,
    )

    assert verdict.ok is True, (
        f"Expected the exemption-claim escape to satisfy the gate, got {verdict.failures}"
    )
    assert not verdict.is_no_op_rework
    assert not any("unchanged since request_changes verdict" in f for f in verdict.failures)
    assert any("test-adequacy" in w and "#2281" in w for w in verdict.warnings)


def test_no_op_rework_empty_commit_without_trailer_still_blocks(tmp_path: Path) -> None:
    pr_state = _no_op_pr_state(_NO_OP_DIFF)
    pr = _green_pr(headRefOid="ccc333", body=_UNCHANGED_BODY)
    pr_commits = [
        _commit("aaa111", "feat: add feature without tests"),
        _commit("ccc333", "chore: empty rework commit"),
    ]

    verdict = run_janitor(
        pr,
        _green_checks(),
        _adequacy_on_config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=_NO_OP_DIFF,
        review_decision=pr_state,
        pr_commits=pr_commits,
    )

    assert verdict.ok is False
    assert verdict.is_no_op_rework
    assert any("PR diff unchanged since request_changes verdict" in f for f in verdict.failures)


def test_no_op_rework_trailer_at_reviewed_head_still_blocks(tmp_path: Path) -> None:
    pr_state = _no_op_pr_state(_NO_OP_DIFF)
    pr = _green_pr(headRefOid="ccc333", body=_UNCHANGED_BODY)
    pr_commits = [
        _commit(
            "aaa111",
            "feat: add feature without tests\n\nTest-exempt: claimed before the verdict",
        ),
        _commit("ccc333", "chore: empty rework commit"),
    ]

    verdict = run_janitor(
        pr,
        _green_checks(),
        _adequacy_on_config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=_NO_OP_DIFF,
        review_decision=pr_state,
        pr_commits=pr_commits,
    )

    assert verdict.ok is False
    assert verdict.is_no_op_rework
    assert any("PR diff unchanged since request_changes verdict" in f for f in verdict.failures)


def test_no_op_rework_body_marker_already_claimed_still_blocks(tmp_path: Path) -> None:
    body = f"{_UNCHANGED_BODY}\n\nTest-exempt: claimed at verdict time"
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": "aaa111",
        "reviewed_patch_id": _calculate_patch_id(_NO_OP_DIFF),
        "reviewed_body_sha256": _body_sha256(body),
    }
    pr = _green_pr(headRefOid="ccc333", body=body)
    pr_commits = [
        _commit("aaa111", "feat: add feature without tests"),
        _commit("ccc333", "chore: empty rework\n\nTest-exempt: claimed at verdict time"),
    ]

    verdict = run_janitor(
        pr,
        _green_checks(),
        _adequacy_on_config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=_NO_OP_DIFF,
        review_decision=pr_state,
        pr_commits=pr_commits,
    )

    assert verdict.ok is False
    assert verdict.is_no_op_rework
    assert any("PR diff unchanged since request_changes verdict" in f for f in verdict.failures)


def test_no_op_rework_exempt_escape_needs_enabled_gate(tmp_path: Path) -> None:
    pr_state = _no_op_pr_state(_NO_OP_DIFF)
    pr = _green_pr(headRefOid="ccc333", body=_UNCHANGED_BODY)
    pr_commits = [
        _commit("aaa111", "feat: add feature without tests"),
        _commit("ccc333", "chore: claim exemption\n\nTest-exempt: gate disabled here"),
    ]

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=_NO_OP_DIFF,
        review_decision=pr_state,
        pr_commits=pr_commits,
    )

    assert verdict.ok is False
    assert verdict.is_no_op_rework
    assert any("PR diff unchanged since request_changes verdict" in f for f in verdict.failures)


def test_no_op_rework_exempt_escape_fails_closed_without_commits(tmp_path: Path) -> None:
    pr_state = _no_op_pr_state(_NO_OP_DIFF)
    pr = _green_pr(headRefOid="ccc333", body=_UNCHANGED_BODY)

    verdict = run_janitor(
        pr,
        _green_checks(),
        _adequacy_on_config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=_NO_OP_DIFF,
        review_decision=pr_state,
        pr_commits=None,
    )

    assert verdict.ok is False
    assert verdict.is_no_op_rework
    assert any("PR diff unchanged since request_changes verdict" in f for f in verdict.failures)


def test_no_op_rework_exempt_escape_fails_closed_on_rewritten_history(tmp_path: Path) -> None:
    pr_state = _no_op_pr_state(_NO_OP_DIFF)
    pr = _green_pr(headRefOid="ccc333", body=_UNCHANGED_BODY)
    pr_commits = [
        _commit("zzz999", "feat: rewritten base commit"),
        _commit("ccc333", "chore: claim exemption\n\nTest-exempt: after a force-push"),
    ]

    verdict = run_janitor(
        pr,
        _green_checks(),
        _adequacy_on_config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=_NO_OP_DIFF,
        review_decision=pr_state,
        pr_commits=pr_commits,
    )

    assert verdict.ok is False
    assert verdict.is_no_op_rework
    assert any("PR diff unchanged since request_changes verdict" in f for f in verdict.failures)


def test_no_op_rework_exempt_escape_reads_reviewed_head_from_decision(tmp_path: Path) -> None:
    pr_state = _no_op_pr_state(_NO_OP_DIFF)
    decision = dict(pr_state, reviewed_head_sha="bbb222")
    pr = _green_pr(headRefOid="ccc333", body=_UNCHANGED_BODY)
    pr_commits = [
        _commit("aaa111", "feat: add feature without tests"),
        _commit("bbb222", "chore: claim exemption\n\nTest-exempt: claimed at review time"),
        _commit("ccc333", "chore: empty rework commit"),
    ]

    verdict = run_janitor(
        pr,
        _green_checks(),
        _adequacy_on_config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        pr_diff=_NO_OP_DIFF,
        review_decision=decision,
        pr_commits=pr_commits,
    )

    assert verdict.ok is False
    assert verdict.is_no_op_rework
    assert any("PR diff unchanged since request_changes verdict" in f for f in verdict.failures)


_RC = {"decision": "request_changes", "reviewed_head_sha": "aaa111"}


@pytest.mark.parametrize(
    ("enabled", "decision", "live_head", "expected"),
    [
        (True, dict(_RC), "ccc333", True),
        (True, dict(_RC), None, True),
        (True, dict(_RC), "", True),
        (True, {"decision": "request_changes"}, "ccc333", True),
        (True, dict(_RC), "aaa111", False),
        (True, {"decision": "approved"}, "ccc333", False),
        (True, {"decision": "blocked"}, "ccc333", False),
        (True, {"decision": "missing"}, "ccc333", False),
        (True, {}, "ccc333", False),
        (True, None, "ccc333", False),
        (False, dict(_RC), "ccc333", False),
        (False, dict(_RC), "aaa111", False),
        (False, {"decision": "approved"}, "ccc333", False),
        (False, None, None, False),
    ],
)
def test_no_op_escape_needs_pr_commits_truth_table(
    enabled: bool,
    decision: dict[str, Any] | None,
    live_head: str | None,
    expected: bool,
) -> None:
    config = TestAdequacyConfig(enabled=enabled, exempt_marker="Test-exempt:")
    assert no_op_escape_needs_pr_commits(config, decision, live_head) is expected


def test_newly_claimed_exempt_reason_returns_post_head_claim() -> None:
    commits = [
        _commit("aaa111", "feat: add feature without tests"),
        _commit("bbb222", "chore: rework\n\nTest-exempt: pure refactor"),
    ]
    assert (
        newly_claimed_exempt_reason("Closes #123.", commits, "aaa111", "Test-exempt:")
        == "pure refactor"
    )


@pytest.mark.parametrize(
    ("body", "commits", "reviewed_head", "marker"),
    [
        ("Closes #123.", [], "aaa111", "Test-exempt:"),
        (
            "Closes #123.",
            [_commit("aaa111", "x\n\nTest-exempt: claim")],
            "",
            "Test-exempt:",
        ),
        (
            "Closes #123.",
            [_commit("aaa111", "x"), _commit("bbb222", "y\n\nTest-exempt: claim")],
            "aaa111",
            "",
        ),
        (
            "Closes #123.",
            [_commit("zzz999", "x"), _commit("bbb222", "y\n\nTest-exempt: claim")],
            "aaa111",
            "Test-exempt:",
        ),
        (
            "Closes #123.",
            [
                _commit("aaa111", "x\n\nTest-exempt: old claim"),
                _commit("bbb222", "chore: rework"),
            ],
            "aaa111",
            "Test-exempt:",
        ),
        (
            "Closes #123.",
            [_commit("aaa111", "x"), _commit("bbb222", "chore: rework")],
            "aaa111",
            "Test-exempt:",
        ),
    ],
)
def test_newly_claimed_exempt_reason_fails_closed(
    body: str,
    commits: list,
    reviewed_head: str,
    marker: str,
) -> None:
    assert newly_claimed_exempt_reason(body, commits, reviewed_head, marker) == ""


def test_newly_claimed_exempt_reason_tolerates_malformed_commit_entries() -> None:
    marker = "Test-exempt:"
    commits = [
        "not-a-mapping",
        42,
        None,
        _commit("aaa111", "feat: base"),
        {"sha": "bbb222"},
        {"sha": "ccc333", "commit": None},
        {"sha": "ddd444", "commit": "not-a-mapping"},
        _commit("eee555", "chore: rework\n\nTest-exempt: still found"),
    ]
    assert newly_claimed_exempt_reason("", commits, "aaa111", marker) == "still found"
    head_is_malformed = [
        {"sha": "aaa111", "commit": None},
        _commit("bbb222", "chore: rework\n\nTest-exempt: after malformed head"),
    ]
    assert (
        newly_claimed_exempt_reason("", head_is_malformed, "aaa111", marker)
        == "after malformed head"
    )
