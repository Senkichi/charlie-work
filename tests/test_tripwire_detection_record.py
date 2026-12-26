from __future__ import annotations

from pathlib import Path

from charlie_work import cli
from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig
from charlie_work.instrumentation import _classify_level
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state
from charlie_work.workflow import (
    OrchestratorApp,
    UNAUTHORIZED_MERGE_DETECTED_KEY,
    summarize_loop_errors,
)

from _fakes_github import FakeGitHub
from _merge_tripwire_fixtures import (
    _ack_unauthorized_merge,
    _arm_unauthorized_merge_tripwire,
    _merged_worker_pr,
)


def _make_app(
    tmp_path: Path,
    fake_gh: FakeGitHub,
    *,
    config: OrchestratorConfig | None = None,
    **kwargs,
) -> tuple[OrchestratorApp, object]:
    if config is None:
        config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, **kwargs)
    return app, paths


def test_summarize_loop_errors_empty_list() -> None:
    summary = summarize_loop_errors([])
    assert summary == {
        "error_prs": [],
        "error_prs_truncated": 0,
        "error_details": [],
        "error_details_truncated": 0,
    }


def test_summarize_loop_errors_dedupes_pr_numbers_preserving_order() -> None:
    errors = [
        {"pr": 501, "error": "first"},
        {"pr": 502, "error": "second"},
        {"pr": 501, "error": "third"},
    ]
    summary = summarize_loop_errors(errors)
    assert summary["error_prs"] == [501, 502]
    assert summary["error_prs_truncated"] == 0


def test_summarize_loop_errors_skips_non_int_and_bool_pr_values() -> None:
    errors = [
        {"pr": "not-an-int", "error": "a"},
        {"pr": None, "error": "b"},
        {"pr": True, "error": "c"},
        {"error": "d"},
        {"pr": 501, "error": "e"},
    ]
    summary = summarize_loop_errors(errors)
    assert summary["error_prs"] == [501]


def test_summarize_loop_errors_pr_cap_and_truncated_count() -> None:
    errors = [{"pr": n, "error": f"err {n}"} for n in range(1, 26)]
    summary = summarize_loop_errors(errors, max_prs=20, max_details=5)
    assert summary["error_prs"] == list(range(1, 21))
    assert summary["error_prs_truncated"] == 5


def test_summarize_loop_errors_detail_cap_and_truncated_count() -> None:
    errors = [{"pr": n, "error": f"err {n}"} for n in range(1, 9)]
    summary = summarize_loop_errors(errors, max_prs=20, max_details=5)
    assert len(summary["error_details"]) == 5
    assert summary["error_details_truncated"] == 3


def test_summarize_loop_errors_long_detail_truncated_to_exact_length() -> None:
    long_text = "x" * 1000
    errors = [{"pr": 501, "error": long_text}]
    summary = summarize_loop_errors(errors, detail_chars=300)
    detail = summary["error_details"][0]
    assert len(detail) == 300
    assert detail.endswith("...")
    assert detail == "x" * 297 + "..."


def test_summarize_loop_errors_short_detail_left_untruncated() -> None:
    errors = [{"pr": 501, "error": "short message"}]
    summary = summarize_loop_errors(errors, detail_chars=300)
    assert summary["error_details"] == ["short message"]


def test_unauthorized_merge_detected_event_fires_once_per_pr_not_once_per_pass(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(fake_gh.prs)
    app._detect_unauthorized_merges(fake_gh.prs)
    app._detect_unauthorized_merges(fake_gh.prs)

    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_detected"]
    assert len(events) == 1, (
        f"expected exactly one unauthorized_merge_detected event across 3 passes "
        f"re-detecting the same PR, got {len(events)}"
    )
    assert events[0]["payload"]["pr"] == 1408

    fake_gh.prs = [*fake_gh.prs, _merged_worker_pr(1392, 1268, "sha-1392")]
    app._detect_unauthorized_merges(fake_gh.prs)
    app._detect_unauthorized_merges(fake_gh.prs)

    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_detected"]
    assert len(events) == 2, (
        f"a new distinct finding must add exactly one more event, got {len(events)}"
    )
    assert sorted(e["payload"]["pr"] for e in events) == [1392, 1408]


def test_unauthorized_merge_detected_record_persists_pr_details(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(fake_gh.prs)

    state = load_state(paths.state_file)
    record = state[UNAUTHORIZED_MERGE_DETECTED_KEY]
    assert set(record.keys()) == {"1408"}
    assert record["1408"]["issue"] == 1404
    assert record["1408"]["detected_at"]


def test_unauthorized_merge_detected_record_does_not_suppress_the_finding(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    first = app._detect_unauthorized_merges(fake_gh.prs)
    assert [d["pr"] for d in first] == [1408]

    state = load_state(paths.state_file)
    assert "1408" in state[UNAUTHORIZED_MERGE_DETECTED_KEY]

    second = app._detect_unauthorized_merges(fake_gh.prs)
    assert [d["pr"] for d in second] == [1408], (
        "a PR recorded in UNAUTHORIZED_MERGE_DETECTED_KEY must still be "
        "returned by _detect_unauthorized_merges -- only an ack may suppress it"
    )

    _ack_unauthorized_merge(paths, 1408, "root cause fixed")
    third = app._detect_unauthorized_merges(fake_gh.prs)
    assert third == [], "acking must still suppress the finding"


def test_unauthorized_merge_detected_writes_nothing_and_emits_nothing_in_dry_run(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh, dry_run=True)
    _arm_unauthorized_merge_tripwire(paths)

    detected = app._detect_unauthorized_merges(fake_gh.prs)
    assert [d["pr"] for d in detected] == [1408], "dry-run must still report the finding"

    state = load_state(paths.state_file)
    assert UNAUTHORIZED_MERGE_DETECTED_KEY not in state, (
        "dry-run must not persist a detected-record"
    )
    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_detected"]
    assert events == [], "dry-run must not emit unauthorized_merge_detected"


def test_tripwire_status_reports_not_armed_when_no_baseline(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)

    result = app.tripwire_status()

    assert result.ok is True
    assert "NOT ARMED" in result.message
    assert result.data["pending"] == []
    assert result.data["pending_count"] == 0


def test_tripwire_status_reports_detected_unacked_pr_as_pending(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(fake_gh.prs)

    result = app.tripwire_status()
    assert result.ok is True
    assert result.data["pending_count"] == 1
    assert result.data["pending"][0]["pr"] == 1408
    assert result.data["detected_count"] == 1
    assert result.data["acknowledged_count"] == 0
    assert "1408" in result.message


def test_tripwire_status_excludes_acked_pr_from_pending(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(fake_gh.prs)
    _ack_unauthorized_merge(paths, 1408, "root cause fixed")

    result = app.tripwire_status()
    assert result.data["pending"] == []
    assert result.data["pending_count"] == 0
    assert result.data["detected_count"] == 1
    assert result.data["acknowledged_count"] == 1
    assert "no pending" in result.message.lower()


def test_classify_level_unauthorized_merge_detected_is_error() -> None:
    assert _classify_level("unauthorized_merge_detected") == "error"


def test_classify_level_paired_bookkeeping_events_stay_info() -> None:
    assert _classify_level("unauthorized_merge_acknowledged") == "info"
    assert _classify_level("unauthorized_merge_baseline_armed") == "info"


def test_cli_tripwire_status_routes_to_app(monkeypatch, tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)
    app._detect_unauthorized_merges(fake_gh.prs)

    monkeypatch.setattr(cli, "build_app", lambda args: app)

    exit_code = cli.main(["tripwire", "status"])
    assert exit_code == 0


def test_cli_tripwire_status_parses_with_no_extra_args(monkeypatch, tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    app, paths = _make_app(tmp_path, fake_gh)
    monkeypatch.setattr(cli, "build_app", lambda args: app)

    exit_code = cli.main(["tripwire", "status"])
    assert exit_code == 0


def test_ack_clears_the_detected_record_so_a_withdrawn_ack_announces_again(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(fake_gh.prs)
    assert "1408" in load_state(paths.state_file)[UNAUTHORIZED_MERGE_DETECTED_KEY]

    result = app.ack_unauthorized_merge(1408, "root cause fixed")
    assert result.ok
    after_ack = load_state(paths.state_file)
    assert "1408" not in after_ack.get(UNAUTHORIZED_MERGE_DETECTED_KEY, {}), (
        "acking must drop the detected-record entry, so the map tracks only "
        "findings that are still open"
    )
    assert app._detect_unauthorized_merges(fake_gh.prs) == []

    state = load_state(paths.state_file)
    state["unauthorized_merge_acknowledged"] = {}
    save_state(paths.state_file, state)

    reported = app._detect_unauthorized_merges(fake_gh.prs)
    assert [d["pr"] for d in reported] == [1408]
    assert "1408" in load_state(paths.state_file)[UNAUTHORIZED_MERGE_DETECTED_KEY]
    events = [
        e
        for e in load_state(paths.state_file)["events"]
        if e.get("kind") == "unauthorized_merge_detected"
    ]
    assert len(events) == 2, (
        "a finding re-detected after its ack was withdrawn must emit a second "
        f"unauthorized_merge_detected event, got {len(events)}"
    )


def test_unauthorized_merge_detected_records_gate_disabled(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    app, paths = _make_app(tmp_path, fake_gh)
    assert app.config.review_dispatch.enabled is False
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(fake_gh.prs)

    state = load_state(paths.state_file)
    record = state[UNAUTHORIZED_MERGE_DETECTED_KEY]["1408"]
    assert record["review_dispatch_enabled"] is False

    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_detected"]
    assert events
    assert events[0]["payload"]["review_dispatch_enabled"] is False


def test_unauthorized_merge_detected_records_gate_enabled(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    app, paths = _make_app(tmp_path, fake_gh, config=config)
    assert app.config.review_dispatch.enabled is True
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(fake_gh.prs)

    state = load_state(paths.state_file)
    record = state[UNAUTHORIZED_MERGE_DETECTED_KEY]["1408"]
    assert record["review_dispatch_enabled"] is True

    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_detected"]
    assert events
    assert events[0]["payload"]["review_dispatch_enabled"] is True


def test_unauthorized_merge_detected_gate_value_reflects_detection_time_config(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    app, paths = _make_app(tmp_path, fake_gh, config=config)
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(fake_gh.prs)

    app.config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))

    state = load_state(paths.state_file)
    record = state[UNAUTHORIZED_MERGE_DETECTED_KEY]["1408"]
    assert record["review_dispatch_enabled"] is True, (
        "the recorded gate value must reflect detection time, not the current config read"
    )
    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_detected"]
    assert events
    assert events[0]["payload"]["review_dispatch_enabled"] is True


def test_tripwire_status_surfaces_review_dispatch_enabled(tmp_path: Path) -> None:
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [_merged_worker_pr(1408, 1404, "sha-1408")]
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
    app, paths = _make_app(tmp_path, fake_gh, config=config)
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(fake_gh.prs)

    result = app.tripwire_status()
    assert result.data["pending_count"] == 1
    assert result.data["pending"][0]["review_dispatch_enabled"] is True
