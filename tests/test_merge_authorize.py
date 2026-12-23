from __future__ import annotations

import json
from pathlib import Path

from charlie_work import cli
from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import _LEVEL_BY_KIND, close_db, query_events
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub
from _merge_tripwire_fixtures import (
    _arm_unauthorized_merge_tripwire,
    _merge_check_app,
    _merged_worker_pr,
    _write_decision,
)


def test_merge_authorize_requires_reason(tmp_path: Path) -> None:
    app, _, _ = _merge_check_app(tmp_path)

    result = app.merge_authorize(456, "", by="operator")

    assert result.ok is False
    assert "reason" in result.message.lower()


def test_authorize_requires_reason_whitespace(tmp_path: Path) -> None:
    app, _, _ = _merge_check_app(tmp_path)

    result = app.merge_authorize(456, "   ", by="operator")

    assert result.ok is False


def test_merge_authorize_records_override_bound_to_live_head(tmp_path: Path) -> None:
    app, paths, _ = _merge_check_app(tmp_path)

    result = app.merge_authorize(456, "CI green, stale decision overridden", by="senkichi")

    assert result.ok is True
    assert result.data["authorized"] is True
    assert result.data["authorized_sha"] == "sha-abc123"
    assert result.data["authorized_by"] == "senkichi"

    decision_path = paths.prs / "pr-456" / "review-decision.json"
    assert decision_path.exists()
    with decision_path.open("r", encoding="utf-8") as handle:
        decision = json.load(handle)
    override = decision["authorized_override"]
    assert override["authorized_sha"] == "sha-abc123"
    assert override["reason"] == "CI green, stale decision overridden"
    assert override["by"] == "senkichi"
    assert "authorized_at" in override


def test_merge_authorize_preserves_existing_review_verdict(tmp_path: Path) -> None:
    app, _, _ = _merge_check_app(tmp_path)
    _write_decision(tmp_path, 456, {"decision": "request_changes", "reviewed_head_sha": "sha-old"})

    result = app.merge_authorize(456, "overridden after rebase", by="senkichi")

    assert result.ok is True
    decision_path = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456" / "review-decision.json"
    with decision_path.open("r", encoding="utf-8") as handle:
        decision = json.load(handle)
    assert decision["decision"] == "request_changes"
    assert decision["reviewed_head_sha"] == "sha-old"
    assert decision["authorized_override"]["authorized_sha"] == "sha-abc123"


def test_authorized_override_survives_subsequent_record_review(tmp_path: Path) -> None:
    app, paths, _ = _merge_check_app(tmp_path)

    auth_result = app.merge_authorize(456, "CI green, stale decision overridden", by="senkichi")
    assert auth_result.ok is True

    decision_path = paths.prs / "pr-456" / "review-decision.json"
    with decision_path.open("r", encoding="utf-8") as handle:
        decision = json.load(handle)
    override_before = decision["authorized_override"]
    assert override_before["authorized_sha"] == "sha-abc123"
    assert override_before["reason"] == "CI green, stale decision overridden"

    review_result = app.record_review(
        456, "approved", summary="lgtm after rebase", verdict_provenance="fresh_llm_review"
    )
    assert review_result.ok is True

    with decision_path.open("r", encoding="utf-8") as handle:
        decision = json.load(handle)
    assert decision["decision"] == "approved"
    assert "authorized_override" in decision, (
        "record_review's full-file overwrite discarded the authorized_override "
        "written by merge_authorize — the tripwire finding this PR exists to "
        "eliminate would resurrect"
    )
    override_after = decision["authorized_override"]
    assert override_after["authorized_sha"] == "sha-abc123"
    assert override_after["reason"] == "CI green, stale decision overridden"
    assert override_after["by"] == "senkichi"

    check_result = app.merge_check(456)
    assert check_result.ok is True
    assert check_result.data["reason"] == "authorized_override"


def test_merge_authorize_creates_decision_file_when_absent(tmp_path: Path) -> None:
    app, paths, _ = _merge_check_app(tmp_path)
    assert not (paths.prs / "pr-456" / "review-decision.json").exists()

    result = app.merge_authorize(456, "no review needed, operator adjudicated", by="op")

    assert result.ok is True
    decision_path = paths.prs / "pr-456" / "review-decision.json"
    assert decision_path.exists()
    with decision_path.open("r", encoding="utf-8") as handle:
        decision = json.load(handle)
    assert "authorized_override" in decision
    assert decision["authorized_override"]["authorized_sha"] == "sha-abc123"


def test_merge_authorize_explicit_sha_binds_to_specified_sha(tmp_path: Path) -> None:
    app, _, _ = _merge_check_app(tmp_path)

    result = app.merge_authorize(456, "authorized specific commit", by="op", sha="sha-explicit")

    assert result.ok is True
    assert result.data["authorized_sha"] == "sha-explicit"


def test_merge_authorize_reachable_through_cli(tmp_path: Path) -> None:
    app, _, _ = _merge_check_app(tmp_path)

    args = cli.build_parser().parse_args(
        ["merge-authorize", "456", "--reason", "operator adjudicated", "--by", "senkichi"]
    )
    assert args.command == "merge-authorize"
    assert args.pr == 456

    result = cli.run_command(app, args)
    assert result.ok is True
    assert result.data["authorized"] is True


def test_merge_authorize_records_info_level_event(tmp_path: Path) -> None:
    assert "merge_authorized" in _LEVEL_BY_KIND, (
        "merge_authorized must be registered in _LEVEL_BY_KIND -- an "
        "unregistered emit-site kind fails test_event_kind_registry_exhaustive"
    )
    assert _LEVEL_BY_KIND["merge_authorized"] == "info", (
        "merge_authorized is an operator audit fact, not a fault -- it "
        "must classify as info, sibling to unauthorized_merge_acknowledged"
    )

    app, paths, _ = _merge_check_app(tmp_path)
    try:
        result = app.merge_authorize(456, "CI green, stale decision overridden", by="senkichi")
        assert result.ok is True

        events = query_events(paths.state_file, kind="merge_authorized")
        assert len(events) == 1
        event = events[0]
        assert event["kind"] == "merge_authorized"
        assert event["level"] == "info"
        assert event["pr_number"] == 456
    finally:
        close_db(paths.state_file)


def test_merge_check_authorizes_via_override_at_current_head(tmp_path: Path) -> None:
    app, _, _ = _merge_check_app(tmp_path)
    _write_decision(
        tmp_path,
        456,
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-old",
            "authorized_override": {
                "by": "senkichi",
                "reason": "CI green, stale decision overridden",
                "authorized_sha": "sha-abc123",
                "authorized_at": "2026-08-13T00:00:00Z",
            },
        },
    )

    result = app.merge_check(456)

    assert result.ok is True
    assert result.data["authorized"] is True
    assert result.data["reason"] == "authorized_override"
    assert result.data["authorized_by"] == "senkichi"


def test_merge_check_override_with_wrong_sha_does_not_authorize(tmp_path: Path) -> None:
    app, _, _ = _merge_check_app(tmp_path)
    _write_decision(
        tmp_path,
        456,
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-old",
            "authorized_override": {
                "by": "senkichi",
                "reason": "authorized old head",
                "authorized_sha": "sha-different",
                "authorized_at": "2026-08-13T00:00:00Z",
            },
        },
    )

    result = app.merge_check(456)

    assert result.ok is False
    assert result.data["reason"] == "not_approved"


def test_merge_check_override_with_empty_reason_does_not_authorize(tmp_path: Path) -> None:
    app, _, _ = _merge_check_app(tmp_path)
    _write_decision(
        tmp_path,
        456,
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-old",
            "authorized_override": {
                "by": "someone",
                "reason": "   ",
                "authorized_sha": "sha-abc123",
                "authorized_at": "2026-08-13T00:00:00Z",
            },
        },
    )

    result = app.merge_check(456)

    assert result.ok is False
    assert result.data["reason"] == "not_approved"


def test_merge_check_override_missing_sha_does_not_authorize(tmp_path: Path) -> None:
    app, _, _ = _merge_check_app(tmp_path)
    _write_decision(
        tmp_path,
        456,
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-old",
            "authorized_override": {
                "by": "someone",
                "reason": "valid reason",
                "authorized_at": "2026-08-13T00:00:00Z",
            },
        },
    )

    result = app.merge_check(456)

    assert result.ok is False
    assert result.data["reason"] == "not_approved"


def test_merge_check_approved_at_head_still_works_alongside_override(
    tmp_path: Path,
) -> None:
    app, _, _ = _merge_check_app(tmp_path)
    _write_decision(tmp_path, 456, {"decision": "approved", "reviewed_head_sha": "sha-abc123"})

    result = app.merge_check(456)

    assert result.ok is True
    assert result.data["reason"] == "approved_at_head"


def _tripwire_app(tmp_path: Path, merged_prs: list[dict]) -> tuple[OrchestratorApp, object]:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    _arm_unauthorized_merge_tripwire(paths)

    class _FakeGH(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.prs = list(merged_prs)

        def merged_pr_list(self):
            return list(merged_prs)

    app = OrchestratorApp(tmp_path, paths, config, _FakeGH())
    return app, paths


def test_tripwire_does_not_flag_pr_with_valid_override(tmp_path: Path) -> None:
    pr = _merged_worker_pr(601, 494, "sha-601")
    app, paths = _tripwire_app(tmp_path, [pr])
    _write_decision(
        tmp_path,
        601,
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-old",
            "authorized_override": {
                "by": "senkichi",
                "reason": "CI green, content reviewed, stale decision overridden",
                "authorized_sha": "sha-601",
                "authorized_at": "2026-08-13T00:00:00Z",
            },
        },
    )

    detected = app._detect_unauthorized_merges()

    assert detected == []


def test_tripwire_flags_pr_with_override_at_wrong_sha(tmp_path: Path) -> None:
    pr = _merged_worker_pr(602, 495, "sha-602")
    app, paths = _tripwire_app(tmp_path, [pr])
    _write_decision(
        tmp_path,
        602,
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-old",
            "authorized_override": {
                "by": "senkichi",
                "reason": "authorized old head",
                "authorized_sha": "sha-different",
                "authorized_at": "2026-08-13T00:00:00Z",
            },
        },
    )

    detected = app._detect_unauthorized_merges()

    assert len(detected) == 1
    assert detected[0]["pr"] == 602


def test_tripwire_flags_pr_with_override_empty_reason(tmp_path: Path) -> None:
    pr = _merged_worker_pr(603, 496, "sha-603")
    app, paths = _tripwire_app(tmp_path, [pr])
    _write_decision(
        tmp_path,
        603,
        {
            "decision": "request_changes",
            "reviewed_head_sha": "sha-old",
            "authorized_override": {
                "by": "someone",
                "reason": "",
                "authorized_sha": "sha-603",
                "authorized_at": "2026-08-13T00:00:00Z",
            },
        },
    )

    detected = app._detect_unauthorized_merges()

    assert len(detected) == 1
    assert detected[0]["pr"] == 603


def test_tripwire_flags_pr_with_no_override(tmp_path: Path) -> None:
    pr = _merged_worker_pr(604, 497, "sha-604")
    app, paths = _tripwire_app(tmp_path, [pr])
    _write_decision(
        tmp_path,
        604,
        {"decision": "request_changes", "reviewed_head_sha": "sha-old"},
    )

    detected = app._detect_unauthorized_merges()

    assert len(detected) == 1
    assert detected[0]["pr"] == 604


def test_tripwire_override_suppresses_finding_for_missing_decision(tmp_path: Path) -> None:
    pr = _merged_worker_pr(605, 498, "sha-605")
    app, paths = _tripwire_app(tmp_path, [pr])
    _write_decision(
        tmp_path,
        605,
        {
            "authorized_override": {
                "by": "senkichi",
                "reason": "operator adjudicated, no review on record",
                "authorized_sha": "sha-605",
                "authorized_at": "2026-08-13T00:00:00Z",
            }
        },
    )

    detected = app._detect_unauthorized_merges()

    assert detected == []


def test_authorized_override_matches_valid_override() -> None:
    from charlie_work.workflow import _authorized_override_matches

    decision = {
        "authorized_override": {
            "by": "op",
            "reason": "valid",
            "authorized_sha": "sha-1",
            "authorized_at": "2026-08-13T00:00:00Z",
        }
    }
    assert _authorized_override_matches(decision, "sha-1") is True


def test_authorized_override_does_not_match_wrong_sha() -> None:
    from charlie_work.workflow import _authorized_override_matches

    decision = {
        "authorized_override": {
            "by": "op",
            "reason": "valid",
            "authorized_sha": "sha-1",
            "authorized_at": "2026-08-13T00:00:00Z",
        }
    }
    assert _authorized_override_matches(decision, "sha-2") is False


def test_authorized_override_does_not_match_empty_reason() -> None:
    from charlie_work.workflow import _authorized_override_matches

    decision = {
        "authorized_override": {
            "by": "op",
            "reason": "",
            "authorized_sha": "sha-1",
            "authorized_at": "2026-08-13T00:00:00Z",
        }
    }
    assert _authorized_override_matches(decision, "sha-1") is False


def test_authorized_override_does_not_match_none_head() -> None:
    from charlie_work.workflow import _authorized_override_matches

    decision = {
        "authorized_override": {
            "by": "op",
            "reason": "valid",
            "authorized_sha": "sha-1",
            "authorized_at": "2026-08-13T00:00:00Z",
        }
    }
    assert _authorized_override_matches(decision, None) is False


def test_authorized_override_does_not_match_no_override() -> None:
    from charlie_work.workflow import _authorized_override_matches

    assert _authorized_override_matches({"decision": "approved"}, "sha-1") is False


def test_authorized_override_does_not_match_non_dict_override() -> None:
    from charlie_work.workflow import _authorized_override_matches

    decision = {"authorized_override": "not a dict"}
    assert _authorized_override_matches(decision, "sha-1") is False
