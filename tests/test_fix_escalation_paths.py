from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from charlie_work.adapters import SessionDispatchResult
from charlie_work.config import (
    DevinConfig,
    OrchestratorConfig,
    ReviewDispatchConfig,
    RuntimeConfig,
    WorkerRoleConfig,
)
from charlie_work.host.fakes import FakeProcessProbe, FakeWorkerLauncher
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp, _collect_escalated_label_subjects

from _fakes_github import FakeGitHub


def _events(state, kind: str) -> list[dict]:
    return [e for e in state.get("events", []) if e.get("kind") == kind]


def _write_review_packet(paths, pr_number: int, head_sha: str) -> None:
    pr_dir = paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    (pr_dir / "pr.json").write_text(
        f'{{"number": {pr_number}, "headRefOid": "{head_sha}"}}', encoding="utf-8"
    )
    (pr_dir / "review-prompt.md").write_text("review prompt", encoding="utf-8")


def _seed_attempt_count(paths, pr_number: int, issue_number: int, count: int) -> None:
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
            "review_dispatch_attempt_count": count,
        }
        save_state(paths.state_file, state)


def test_dispatch_reviews_attempt_cap_escalates_with_label(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_attempt_count(paths, 456, 123, 2)

    result = app.dispatch_reviews()

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "escalated"
    assert state["issues"]["123"]["status"] == "escalated"
    assert (123, config.labels.operator_queue) in fake_gh.labels_added

    escalated_events = _events(state, "review_dispatch_escalated")
    assert len(escalated_events) == 1
    assert escalated_events[0]["payload"]["attempt_count"] == 2
    assert escalated_events[0]["payload"]["reason"] == "max_review_dispatch_attempts_exceeded"


def _seed_dispatched_at_cap(paths, pr_number: int, issue_number: int, count: int) -> None:
    from datetime import UTC, datetime

    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
            "review_dispatch_attempt_count": count,
            "review_dispatch_status": "review_dispatch_dispatched",
            "review_dispatched_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "reviewer_pid": 424242,
            "reviewer_process_start_time": 1.0,
        }
        save_state(paths.state_file, state)


def test_attempt_cap_never_escalates_over_live_reviewer(tmp_path: Path, fake_host) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_dispatched_at_cap(paths, 456, 123, 2)
    fake_host(probe=FakeProcessProbe({424242: 1.0}))

    result = app.dispatch_reviews()

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"].get("status") != "escalated"
    assert state["prs"]["456"]["review_dispatch_status"] == "review_dispatch_dispatched"
    assert state["prs"]["456"]["reviewer_pid"] == 424242
    assert _events(state, "review_dispatch_escalated") == []
    assert (123, config.labels.human_needed) not in fake_gh.labels_added


def test_attempt_cap_still_escalates_dead_dispatched_claim(tmp_path: Path, fake_host) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_dispatched_at_cap(paths, 456, 123, 2)
    fake_host(probe=FakeProcessProbe())

    result = app.dispatch_reviews()

    assert result.ok is True
    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "escalated"
    assert len(_events(state, "review_dispatch_escalated")) == 1


def test_dispatch_reviews_attempt_cap_escalation_label_failure_records_error(
    tmp_path: Path,
) -> None:
    class LabelFailingGitHub(FakeGitHub):
        def add_issue_label(self, number: int, label: str) -> bool:
            self.labels_added.append((number, label))
            return False

    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = LabelFailingGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_attempt_count(paths, 456, 123, 2)

    app.dispatch_reviews()

    state = load_state(paths.state_file)
    assert state["prs"]["456"]["status"] == "escalated"
    label_error = state["issues"]["123"].get("label_error")
    assert label_error is not None
    assert label_error["edge"] == "operator_queued"
    assert label_error["outcome"] == "partial_failure"
    assert label_error["add_failures"] == [[123, config.labels.operator_queue]]


class _ABSENT: ...


def _seed_escalated_pr(
    paths, pr_number: int, issue_number: int, *, label_error: object = _ABSENT
) -> None:
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
            "status": "escalated",
            "review_dispatch_attempt_count": 3,
            "review_dispatch_status": "review_dispatch_failed",
        }
        issue_entry: dict[str, Any] = {
            "number": issue_number,
            "status": "escalated",
        }
        if label_error is not _ABSENT:
            issue_entry["label_error"] = label_error
        state["issues"][str(issue_number)] = issue_entry
        save_state(paths.state_file, state)


def test_dispatch_reviews_self_heals_escalated_label_never_attempted(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_escalated_pr(paths, 456, 123)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["escalated_skipped"] == [456]
    assert (123, config.labels.human_needed) in fake_gh.labels_added
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["label_error"] is None
    repair_events = _events(state, "escalated_label_repaired")
    assert len(repair_events) == 1
    assert 123 in repair_events[0]["payload"]["issue_numbers"]


def test_dispatch_reviews_self_heals_escalated_label_error_retry(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_escalated_pr(
        paths,
        456,
        123,
        label_error={"edge": "escalated", "outcome": "partial_failure"},
    )

    result = app.dispatch_reviews()

    assert result.ok is True
    assert (123, config.labels.human_needed) in fake_gh.labels_added
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["label_error"] is None


def test_dispatch_reviews_self_heals_mechanical_escalation_to_operator_queue(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_escalated_pr(paths, 456, 123)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"]["reason_class"] = "mechanical"
        save_state(paths.state_file, state)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["escalated_skipped"] == [456]
    assert (123, config.labels.operator_queue) in fake_gh.labels_added
    assert (123, config.labels.human_needed) not in fake_gh.labels_added
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["label_error"] is None
    repair_events = _events(state, "escalated_label_repaired")
    assert len(repair_events) == 1
    assert 123 in repair_events[0]["payload"]["issue_numbers"]


def test_dispatch_reviews_repair_does_not_clobber_correct_operator_queue_label(
    tmp_path: Path,
) -> None:
    class SpyGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issue_view_calls: list[int] = []

        def issue_view(self, number: int):
            self.issue_view_calls.append(number)
            return super().issue_view(number)

    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = SpyGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_escalated_pr(
        paths,
        456,
        123,
        label_error={"edge": "operator_queued", "outcome": "partial_failure"},
    )
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"]["123"]["reason_class"] = "mechanical"
        save_state(paths.state_file, state)
    fake_gh.issues[0]["labels"] = [{"name": config.labels.operator_queue}]

    result = app.dispatch_reviews()

    assert result.ok is True
    assert fake_gh.issue_view_calls == [123]
    assert (123, config.labels.human_needed) not in fake_gh.labels_added
    assert (123, config.labels.operator_queue) not in fake_gh.labels_added
    assert (123, config.labels.operator_queue) not in fake_gh.labels_removed
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["label_error"] is None


def test_dispatch_reviews_skips_repair_when_label_already_verified(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class SpyGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issue_view_calls: list[int] = []

        def issue_view(self, number: int):
            self.issue_view_calls.append(number)
            return super().issue_view(number)

    fake_gh = SpyGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_escalated_pr(paths, 456, 123, label_error=None)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert fake_gh.issue_view_calls == []
    assert (123, config.labels.human_needed) not in fake_gh.labels_added


def test_dispatch_reviews_repair_skips_when_status_no_longer_escalated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json as _json

    from charlie_work import workflow as wf
    from charlie_work.state import PASSIVE_OPEN_STATUS

    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=False, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class SpyGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issue_view_calls: list[int] = []

        def issue_view(self, number: int):
            self.issue_view_calls.append(number)
            return super().issue_view(number)

    fake_gh = SpyGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_escalated_pr(paths, 456, 123)

    original_collect = wf._collect_escalated_label_subjects
    raced = [0]

    def racing_collect(state):
        subjects = original_collect(state)
        if subjects and not raced[0]:
            raced[0] = 1
            on_disk = _json.loads(paths.state_file.read_text())
            if "456" in on_disk.get("prs", {}):
                on_disk["prs"]["456"]["status"] = PASSIVE_OPEN_STATUS
                for field in ("review_dispatch_attempt_count", "review_dispatch_status"):
                    on_disk["prs"]["456"].pop(field, None)
            if "123" in on_disk.get("issues", {}):
                on_disk["issues"]["123"]["status"] = PASSIVE_OPEN_STATUS
                on_disk["issues"]["123"].pop("label_error", None)
            paths.state_file.write_text(_json.dumps(on_disk))
        return subjects

    monkeypatch.setattr(wf, "_collect_escalated_label_subjects", racing_collect)

    result = app.dispatch_reviews()

    assert raced[0] == 1

    assert result.ok is True
    assert (123, config.labels.human_needed) not in fake_gh.labels_added
    assert fake_gh.issue_view_calls == []
    state = load_state(paths.state_file)
    assert _events(state, "escalated_label_repaired") == []


def test_dispatch_reviews_dry_run_no_mutation_for_escalated_pr(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=True, max_review_dispatch_attempts=2)
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class SpyGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issue_view_calls: list[int] = []

        def issue_view(self, number: int):
            self.issue_view_calls.append(number)
            return super().issue_view(number)

    fake_gh = SpyGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, dry_run=True)
    _write_review_packet(paths, 456, "sha-abc123")
    _seed_escalated_pr(paths, 456, 123)

    state_before = load_state(paths.state_file)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["escalated_skipped"] == [456]
    assert (123, config.labels.human_needed) not in fake_gh.labels_added
    assert fake_gh.issue_view_calls == []
    state_after = load_state(paths.state_file)
    assert state_after["issues"]["123"] == state_before["issues"]["123"]
    assert _events(state_after, "escalated_label_repaired") == []


def _seed_many_escalated(paths, fake_gh: FakeGitHub, pairs: list[tuple[int, int]]) -> None:
    for pr_number, issue_number in pairs:
        _seed_escalated_pr(paths, pr_number, issue_number)
        fake_gh.issues.append(
            {
                "number": issue_number,
                "title": f"issue {issue_number}",
                "labels": [],
                "state": "OPEN",
            }
        )


def test_escalated_label_repair_runs_with_review_dispatch_disabled(tmp_path: Path) -> None:
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class SpyGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issue_view_calls: list[int] = []

        def issue_view(self, number: int):
            self.issue_view_calls.append(number)
            return super().issue_view(number)

    fake_gh = SpyGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _seed_escalated_pr(paths, 456, 123)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data.get("disabled") is True
    assert (123, config.labels.human_needed) in fake_gh.labels_added
    assert fake_gh.issue_view_calls == [123]
    assert result.data["escalated_labels_repaired"]["issue_numbers"] == [123]
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["label_error"] is None
    repair_events = _events(state, "escalated_label_repaired")
    assert len(repair_events) == 1
    assert repair_events[0]["payload"]["issue_numbers"] == [123]


def test_escalated_label_repair_covers_blocked_status(tmp_path: Path) -> None:
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "blocked",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "blocked",
            "reason_class": "judgment",
        }
        save_state(paths.state_file, state)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert (123, config.labels.human_needed) in fake_gh.labels_added
    state = load_state(paths.state_file)
    assert state["issues"]["123"]["label_error"] is None
    assert result.data["escalated_labels_repaired"]["issue_numbers"] == [123]
    repair_events = _events(state, "escalated_label_repaired")
    assert len(repair_events) == 1
    assert repair_events[0]["payload"]["issue_numbers"] == [123]


def test_collect_escalated_label_subjects_includes_blocked_status() -> None:
    state = {"prs": {"456": {"status": "blocked", "issue_number": 123}}, "issues": {}}
    assert _collect_escalated_label_subjects(state) == [(456, 123)]

    state = {"prs": {}, "issues": {"123": {"status": "blocked"}}}
    assert _collect_escalated_label_subjects(state) == [(None, 123)]


def test_escalated_label_repair_skips_blocked_pr_whose_issue_already_resolved(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "blocked",
        }
        state["issues"]["123"] = {
            "number": 123,
            "status": "approved",
            "merge_alert": "OK",
        }
        save_state(paths.state_file, state)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert fake_gh.labels_added == []
    assert fake_gh.labels_removed == []
    state = load_state(paths.state_file)
    assert "label_error" not in state["issues"]["123"]
    assert state["issues"]["123"]["status"] == "approved"
    assert result.data["escalated_labels_repaired"] == {
        "issue_numbers": [],
        "failures": [],
        "errored": [],
        "deferred": 0,
    }


class _FailingAddGitHub(FakeGitHub):
    def add_issue_label(self, number: int, label: str) -> bool:
        self.labels_added.append((number, label))
        return False


def test_escalated_label_repair_records_the_actual_status_as_the_edge(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = _FailingAddGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["prs"]["456"] = {"number": 456, "issue_number": 123, "status": "blocked"}
        state["issues"]["123"] = {"number": 123, "status": "blocked", "reason_class": "judgment"}
        save_state(paths.state_file, state)

    app.dispatch_reviews()

    state = load_state(paths.state_file)
    label_error = state["issues"]["123"]["label_error"]
    assert label_error is not None
    assert label_error["edge"] == "blocked"


def test_escalated_label_repair_is_bounded_per_pass(tmp_path: Path) -> None:
    pairs = [(601, 201), (602, 202), (603, 203), (604, 204), (605, 205)]
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=False),
        runtime=RuntimeConfig(escalated_label_repair_max_per_pass=2),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _seed_many_escalated(paths, fake_gh, pairs)

    repaired1 = app.dispatch_reviews().data["escalated_labels_repaired"]
    assert repaired1["issue_numbers"] == [201, 202]
    assert repaired1["deferred"] == 3

    repaired2 = app.dispatch_reviews().data["escalated_labels_repaired"]
    assert repaired2["issue_numbers"] == [203, 204]
    assert repaired2["deferred"] == 1

    repaired3 = app.dispatch_reviews().data["escalated_labels_repaired"]
    assert repaired3["issue_numbers"] == [205]
    assert repaired3["deferred"] == 0

    state = load_state(paths.state_file)
    for _, issue_number in pairs:
        assert state["issues"][str(issue_number)]["label_error"] is None
        assert (issue_number, config.labels.human_needed) in fake_gh.labels_added

    repaired4 = app.dispatch_reviews().data["escalated_labels_repaired"]
    assert repaired4 == {"issue_numbers": [], "failures": [], "errored": [], "deferred": 0}


def test_escalated_label_repair_cap_zero_means_unlimited(tmp_path: Path) -> None:
    pairs = [(601, 201), (602, 202), (603, 203), (604, 204), (605, 205)]
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(enabled=False),
        runtime=RuntimeConfig(escalated_label_repair_max_per_pass=0),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _seed_many_escalated(paths, fake_gh, pairs)

    result = app.dispatch_reviews()

    repaired = result.data["escalated_labels_repaired"]
    assert repaired["issue_numbers"] == [201, 202, 203, 204, 205]
    assert repaired["deferred"] == 0
    for _, issue_number in pairs:
        assert (issue_number, config.labels.human_needed) in fake_gh.labels_added


def test_escalated_label_repair_skipped_under_dry_run(tmp_path: Path) -> None:
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))

    class SpyGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issue_view_calls: list[int] = []

        def issue_view(self, number: int):
            self.issue_view_calls.append(number)
            return super().issue_view(number)

    live_dir = tmp_path / "live"
    live_dir.mkdir()
    live_paths = runtime_paths(live_dir, config.runtime.state_dir)
    live_gh = SpyGitHub()
    live_app = OrchestratorApp(live_dir, live_paths, config, live_gh)
    _seed_escalated_pr(live_paths, 456, 123)

    live_result = live_app.dispatch_reviews()

    assert (123, config.labels.human_needed) in live_gh.labels_added
    assert live_gh.issue_view_calls == [123]
    live_state = load_state(live_paths.state_file)
    assert live_state["issues"]["123"]["label_error"] is None
    assert len(_events(live_state, "escalated_label_repaired")) == 1
    assert live_result.data["escalated_labels_repaired"]["issue_numbers"] == [123]

    dry_dir = tmp_path / "dry"
    dry_dir.mkdir()
    dry_paths = runtime_paths(dry_dir, config.runtime.state_dir)
    dry_gh = SpyGitHub()
    dry_app = OrchestratorApp(dry_dir, dry_paths, config, dry_gh, dry_run=True)
    _seed_escalated_pr(dry_paths, 456, 123)
    state_before = load_state(dry_paths.state_file)

    dry_result = dry_app.dispatch_reviews()

    assert dry_gh.issue_view_calls == []
    assert (123, config.labels.human_needed) not in dry_gh.labels_added
    state_after = load_state(dry_paths.state_file)
    assert state_after["issues"]["123"] == state_before["issues"]["123"]
    assert _events(state_after, "escalated_label_repaired") == []
    assert dry_result.data["escalated_labels_repaired"] == {
        "issue_numbers": [],
        "failures": [],
        "errored": [],
        "deferred": 0,
    }


def test_escalated_label_repair_defers_on_github_error(tmp_path: Path) -> None:
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class RaisingGitHub(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issue_view_calls: list[int] = []

        def issue_view(self, number: int):
            self.issue_view_calls.append(number)
            raise RuntimeError("transient GitHub failure")

    fake_gh = RaisingGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _seed_escalated_pr(paths, 456, 123)

    result = app.dispatch_reviews()

    assert fake_gh.issue_view_calls == [123]

    assert result.ok is True
    assert result.data["escalated_labels_repaired"] == {
        "issue_numbers": [],
        "failures": [],
        "errored": [123],
        "deferred": 0,
    }
    assert (123, config.labels.human_needed) not in fake_gh.labels_added
    state = load_state(paths.state_file)
    assert "label_error" not in state["issues"]["123"]
    events = _events(state, "escalated_label_repaired")
    assert len(events) == 1
    assert events[0]["payload"]["errored"] == [123]
    assert events[0]["payload"]["issue_numbers"] == []
    assert events[0]["payload"]["failures"] == []


def test_dispatch_reviews_keeps_its_state_lock_guard(tmp_path: Path, monkeypatch) -> None:
    from charlie_work import workflow as wf
    from charlie_work.state import StateLockBusy

    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    _seed_escalated_pr(paths, 456, 123)

    def busy_lock(*_args, **_kwargs):
        raise StateLockBusy("simulated contention")

    monkeypatch.setattr(wf, "state_lock", busy_lock)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert result.data["pass_skipped"] is True
    assert result.data["reason"] == "state_lock_busy"
    assert (123, config.labels.human_needed) not in fake_gh.labels_added


def test_escalated_label_repair_event_level_discriminates_errored_from_clean(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=False))

    class RaisingGitHub(FakeGitHub):
        def issue_view(self, number: int):
            raise RuntimeError("transient GitHub failure")

    errored_paths = runtime_paths(tmp_path / "errored", config.runtime.state_dir)
    errored_app = OrchestratorApp(tmp_path / "errored", errored_paths, config, RaisingGitHub())
    _seed_escalated_pr(errored_paths, 456, 123)
    errored_app.dispatch_reviews()

    errored_rows = query_events(errored_paths.state_file, kind="escalated_label_repaired")
    assert len(errored_rows) == 1
    assert errored_rows[0]["payload"]["errored"] == [123]
    assert errored_rows[0]["level"] == "warning"

    clean_gh = FakeGitHub()
    clean_paths = runtime_paths(tmp_path / "clean", config.runtime.state_dir)
    clean_app = OrchestratorApp(tmp_path / "clean", clean_paths, config, clean_gh)
    _seed_escalated_pr(clean_paths, 456, 123)
    clean_app.dispatch_reviews()

    clean_rows = query_events(clean_paths.state_file, kind="escalated_label_repaired")
    assert len(clean_rows) == 1
    assert clean_rows[0]["payload"]["errored"] == []
    assert clean_rows[0]["payload"]["issue_numbers"] == [123]
    assert clean_rows[0]["level"] == "info"


def test_collect_escalated_label_subjects_pr_yields_pr_and_issue() -> None:
    state = {"prs": {"456": {"status": "escalated", "issue_number": 123}}, "issues": {}}
    assert _collect_escalated_label_subjects(state) == [(456, 123)]


def test_collect_escalated_label_subjects_issue_with_no_pr_yields_none_pr() -> None:
    state = {"prs": {}, "issues": {"123": {"status": "escalated"}}}
    assert _collect_escalated_label_subjects(state) == [(None, 123)]


def test_collect_escalated_label_subjects_dedupes_prefers_pr_derived_pair() -> None:
    state = {
        "prs": {"456": {"status": "escalated", "issue_number": 123}},
        "issues": {"123": {"status": "escalated"}},
    }
    assert _collect_escalated_label_subjects(state) == [(456, 123)]


def test_collect_escalated_label_subjects_ignores_non_escalated_records() -> None:
    state = {
        "prs": {"456": {"status": "pr_open", "issue_number": 123}},
        "issues": {"123": {"status": "queued"}},
    }
    assert _collect_escalated_label_subjects(state) == []


def test_collect_escalated_label_subjects_skips_malformed_entries_without_raising() -> None:
    state = {
        "prs": {
            "456": "not-a-dict",
            "abc": {"status": "escalated", "issue_number": 123},
            "789": {"status": "escalated"},
            "999": {"status": "escalated", "issue_number": 321},
        },
        "issues": {
            "111": "not-a-dict",
            "xyz": {"status": "escalated"},
            "222": {"status": "escalated"},
        },
    }
    assert _collect_escalated_label_subjects(state) == [(None, 222), (999, 321)]


def test_record_review_escalated_pr_blocks_and_writes_no_decision(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {"number": 456, "issue_number": 123, "status": "escalated"}
        save_state(app.paths.state_file, state)
    before = load_state(app.paths.state_file)

    result = app.record_review(
        456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review"
    )

    assert result.ok is False
    assert "unescalate" in result.message
    assert result.data["escalated"] is True
    decision_path = app.paths.prs / "pr-456" / "review-decision.json"
    assert not decision_path.exists()
    after = load_state(app.paths.state_file)
    assert after["prs"] == before["prs"]
    assert after["issues"] == before["issues"]
    assert after["events"] == before["events"]


def test_record_review_escalated_linked_issue_blocks_even_if_pr_state_is_clean(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"]["123"] = {"number": 123, "status": "escalated"}
        save_state(app.paths.state_file, state)

    result = app.record_review(
        456, "approved", summary="lgtm", verdict_provenance="fresh_llm_review"
    )

    assert result.ok is False
    assert "unescalate" in result.message
    decision_path = app.paths.prs / "pr-456" / "review-decision.json"
    assert not decision_path.exists()


def _closed_pr_app(tmp_path: Path) -> tuple[OrchestratorApp, FakeGitHub]:
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(sys.executable, "-c", "import sys; sys.exit(1)"),
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "CLOSED"
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    return app, fake_gh


def _fake_dispatch_sessions_factory(failure_kind: str | None):
    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=False,
                error="launch failed",
                failure_kind=failure_kind,
            )
            for request in requests
        ]

    return fake_dispatch_sessions


def test_dispatch_deterministic_failure_kind_escalates_on_first_failure(
    tmp_path: Path, fake_host
) -> None:
    app, fake_gh = _closed_pr_app(tmp_path)
    fake_host(
        worker_launch=FakeWorkerLauncher(
            [_fake_dispatch_sessions_factory("worktree_unsafe_shim_dirt")]
        )
    )

    result = app.dispatch(limit=1)

    assert result.ok is False
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "worktree_unsafe_shim_dirt"
    assert len(state["issues"]["123"]["dispatch_failed_at"]) == 1
    assert (123, app.config.labels.operator_queue) in fake_gh.labels_added


def test_dispatch_worktree_unsafe_local_commits_escalates_as_judgment(
    tmp_path: Path, fake_host
) -> None:
    app, fake_gh = _closed_pr_app(tmp_path)
    fake_host(
        worker_launch=FakeWorkerLauncher(
            [_fake_dispatch_sessions_factory("worktree_unsafe_local_commits")]
        )
    )

    result = app.dispatch(limit=1)

    assert result.ok is False
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "escalated"
    assert state["issues"]["123"]["escalation_reason"] == "worktree_unsafe_local_commits"
    assert state["issues"]["123"]["reason_class"] == "judgment"
    assert len(state["issues"]["123"]["dispatch_failed_at"]) == 1
    assert (123, app.config.labels.human_needed) in fake_gh.labels_added


def test_dispatch_non_deterministic_failure_kind_still_uses_redispatch_cap(
    tmp_path: Path, fake_host
) -> None:
    app, fake_gh = _closed_pr_app(tmp_path)
    fake_host(worker_launch=FakeWorkerLauncher([_fake_dispatch_sessions_factory(None)]))

    result = app.dispatch(limit=1)

    assert result.ok is False
    state = load_state(app.paths.state_file)
    assert state["issues"]["123"]["status"] == "dispatch_failed"
    assert "escalation_reason" not in state["issues"]["123"]
    assert (123, app.config.labels.human_needed) not in fake_gh.labels_added


def _seed_dispatch_failed_at(paths, issue_number: int, attempts: list[str]) -> None:
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(issue_number)] = {
            **state["issues"].get(str(issue_number), {}),
            "dispatch_failed_at": attempts,
            "escalation_reason": "stale_prior_reason",
            "reason_class": "mechanical",
        }
        save_state(paths.state_file, state)


def _fake_dispatch_result_factory(
    *,
    ok: bool,
    failure_kind: str | None,
    pid: int | None,
    process_start_time: float | None,
):
    def fake_dispatch_sessions(_repo_root, _manifest, _results, _settings, requests):
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="command",
                ok=ok,
                error=None if ok else "launch failed",
                failure_kind=failure_kind,
                pid=pid,
                process_start_time=process_start_time,
            )
            for request in requests
        ]

    return fake_dispatch_sessions


@pytest.mark.parametrize(
    (
        "scenario",
        "ok",
        "failure_kind",
        "pid_alive",
        "expect_status",
        "expect_dispatch_failed_at_len",
        "expect_escalation_reason",
    ),
    [
        ("ok", True, None, None, "dispatched", None, None),
        (
            "live_worker",
            False,
            "live_worker_redispatch_averted",
            True,
            "dispatched",
            None,
            None,
        ),
        (
            "phantom_live_worker",
            False,
            "live_worker_redispatch_averted",
            False,
            "dispatch_failed",
            None,
            None,
        ),
        ("transient_failure_under_cap", False, None, None, "dispatch_failed", 2, None),
        (
            "deterministic_failure_escalates_first_try",
            False,
            "worktree_unsafe_shim_dirt",
            None,
            "escalated",
            2,
            "worktree_unsafe_shim_dirt",
        ),
    ],
)
def test_dispatch_outcome_field_sets_pin_the_collapsed_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_host,
    scenario: str,
    ok: bool,
    failure_kind: str | None,
    pid_alive: bool | None,
    expect_status: str,
    expect_dispatch_failed_at_len: int | None,
    expect_escalation_reason: str | None,
) -> None:
    if failure_kind == "live_worker_redispatch_averted" and pid_alive is False:
        from _worktree_fixtures import _init_repo

        _init_repo(tmp_path)

    app, fake_gh = _closed_pr_app(tmp_path)
    _seed_dispatch_failed_at(app.paths, 123, ["2020-01-01T00:00:00+00:00"])
    fake_host(
        worker_launch=FakeWorkerLauncher(
            [
                _fake_dispatch_result_factory(
                    ok=ok,
                    failure_kind=failure_kind,
                    pid=12345 if pid_alive is not None else None,
                    process_start_time=1_234_567.0 if pid_alive is not None else None,
                )
            ]
        )
    )
    if pid_alive is not None:
        fake_host(probe=FakeProcessProbe({12345: 1_234_567.0} if pid_alive else {}))

    app.dispatch(limit=1)

    state = load_state(app.paths.state_file)
    entry = state["issues"]["123"]

    assert entry["status"] == expect_status, scenario
    if expect_dispatch_failed_at_len is None:
        assert "dispatch_failed_at" not in entry, scenario
    else:
        assert len(entry["dispatch_failed_at"]) == expect_dispatch_failed_at_len, scenario
    if expect_escalation_reason is None:
        assert "escalation_reason" not in entry, scenario
        assert "reason_class" not in entry, scenario
    else:
        assert entry["escalation_reason"] == expect_escalation_reason, scenario
        assert entry["reason_class"] == "mechanical", scenario
