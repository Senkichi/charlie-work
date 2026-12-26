"""Direct tests for the Reviewer dispatch apply shell."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

import pytest
from _fakes_github import FakeGitHub
from _review_fixtures import (
    _dispatch_reviews_app,
    _fake_claude_worker_record,
    _write_review_packet,
)
from charlie_work import role_quota_ledger, role_selection
from charlie_work.atomic_write import write_json_atomic
from charlie_work.config import OrchestratorConfig
from charlie_work.host.fakes import FakeClock, FakeReviewLauncher
from charlie_work.paths import runtime_paths
from charlie_work.review_claim.apply import (
    DispatchDifferences,
    DispatchEventShape,
    DispatchReport,
    QuotaConsequence,
    ReviewSubject,
    run_reviewer_dispatch,
)
from charlie_work.state import empty_state, load_state
from charlie_work.workflow import OrchestratorApp

QUOTA_ERROR = "Error: usage quota has been exhausted."


def _subjects(*prs: int) -> list[ReviewSubject]:
    return [ReviewSubject(pr, pr + 100) for pr in prs]


def _head(pr_number: int) -> tuple[str, str]:
    return (f"agent/issue-{pr_number}-x", f"head-{pr_number}")


def _app(
    root: Path,
    fake_host: Callable[..., Any],
    outcomes: list[Any] = [],
    *,
    prs: tuple[int, ...] = (7,),
    prompts: tuple[int, ...] | None = None,
) -> tuple[OrchestratorApp, FakeReviewLauncher]:
    root.mkdir(parents=True, exist_ok=True)
    launcher = FakeReviewLauncher(outcomes)
    fake_host(launch=launcher, clock=FakeClock(start=datetime.now(UTC)))
    config = OrchestratorConfig()
    paths = runtime_paths(root, config.runtime.state_dir)
    app = OrchestratorApp(
        root,
        paths,
        config,
        FakeGitHub(),
        fleet_dir_override=str(root / "fleet"),
    )
    data = empty_state()
    for pr in prs:
        data["prs"][str(pr)] = {"number": pr, "branch": f"agent/issue-{pr}-x"}
    write_json_atomic(paths.state_file, data)
    for pr in prompts if prompts is not None else prs:
        pr_dir = paths.prs / f"pr-{pr}"
        pr_dir.mkdir(parents=True, exist_ok=True)
        (pr_dir / "review-prompt.md").write_text(f"review {pr}\n", encoding="utf-8")
    return app, launcher


def _run(
    app: OrchestratorApp,
    subjects: list[ReviewSubject],
    differences: DispatchDifferences,
) -> Any:
    role_sel = role_selection.select_for_config(app.config.reviewer.chain, app.config)
    role_cfg = role_selection.reviewer_config_for(app.config, role_sel)
    return run_reviewer_dispatch(
        app, subjects, role_sel=role_sel, role_cfg=role_cfg, differences=differences
    )


def _differences(
    resolve_head: Callable[[int], tuple[str, str] | str] = _head,
    *,
    stamp_issue_number: bool = False,
    quota: QuotaConsequence = QuotaConsequence.LEDGER_ONLY,
    event_shape: DispatchEventShape = DispatchEventShape.LOCAL,
) -> DispatchDifferences:
    return DispatchDifferences(
        resolve_head=resolve_head,
        stamp_issue_number=stamp_issue_number,
        quota=quota,
        event_shape=event_shape,
        event_extras={},
    )


def _record(app: OrchestratorApp, pr: int) -> dict[str, Any]:
    return load_state(app.paths.state_file)["prs"][str(pr)]


def _events(app: OrchestratorApp, kind: str) -> list[dict[str, Any]]:
    return [event for event in load_state(app.paths.state_file)["events"] if event["kind"] == kind]


def test_pending_claim_is_on_disk_when_the_first_launch_runs(
    tmp_path: Path, fake_host: Callable[..., Any]
) -> None:
    observed: dict[str, Any] = {}

    def outcome(harness: str, kwargs: dict[str, Any]) -> Any:
        data = json.loads(app.paths.state_file.read_text(encoding="utf-8"))
        observed.update(data["prs"]["7"])
        return _fake_claude_worker_record(7, kwargs["branch"])

    app, _ = _app(tmp_path, fake_host, [outcome])

    report = _run(app, _subjects(7), _differences())

    assert len(report.launched) == 1
    assert observed["review_dispatch_status"] == "review_dispatch_pending"
    assert observed["review_dispatch_pending_at"]
    assert observed["review_dispatch_attempt_count"] == 1
    assert _record(app, 7)["review_dispatch_status"] == "review_dispatch_dispatched"


def test_launch_failure_settles_failed_with_the_error(
    tmp_path: Path, fake_host: Callable[..., Any]
) -> None:
    app, _ = _app(tmp_path, fake_host, ["boom"])

    report = _run(app, _subjects(7), _differences())

    assert report.failed == ({"pr": 7, "error": "boom"},)
    record = _record(app, 7)
    assert record["review_dispatch_status"] == "review_dispatch_failed"
    assert record["review_dispatch_error"] == "boom"
    assert record["review_dispatch_attempt_count"] == 1
    assert record["reviewer_pid"] is None


def test_quota_tail_stops_the_batch_and_refunds_unreached_subjects(
    tmp_path: Path, fake_host: Callable[..., Any]
) -> None:
    app, launcher = _app(tmp_path, fake_host, [QUOTA_ERROR], prs=(7, 8))

    report = _run(app, _subjects(7, 8), _differences())

    assert report.quota_hit is True
    assert report.launched == ()
    assert report.failed == ()
    assert len(launcher.requests) == 1
    for pr in (7, 8):
        record = _record(app, pr)
        assert record["review_dispatch_status"] is None
        assert record["review_dispatch_pending_at"] is None
        assert record["review_dispatch_attempt_count"] == 0


def test_ledger_only_records_the_ledger_and_arms_no_backoff(
    tmp_path: Path, fake_host: Callable[..., Any]
) -> None:
    app, _ = _app(tmp_path, fake_host, [QUOTA_ERROR])

    report = _run(app, _subjects(7), _differences())

    assert report.quota_hit is True
    data = load_state(app.paths.state_file)
    assert "reviewer_quota" not in data
    assert _events(app, "review_quota_exhausted") == []
    ledger = json.loads(role_quota_ledger.ledger_path().read_text(encoding="utf-8"))
    records = list(ledger["restrictions"].values())
    assert len(records) == 1
    assert records[0]["source"] == "local_launch_quota_hit"


def test_repo_backoff_arms_backoff_and_emits_review_quota_exhausted(
    tmp_path: Path, fake_host: Callable[..., Any]
) -> None:
    app, _ = _app(tmp_path, fake_host, [QUOTA_ERROR])
    differences = _differences(
        quota=QuotaConsequence.REPO_BACKOFF, event_shape=DispatchEventShape.PR
    )

    report = _run(app, _subjects(7), differences)

    assert report.quota_hit is True
    data = load_state(app.paths.state_file)
    assert data["reviewer_quota"]["throttled_until"]
    events = _events(app, "review_quota_exhausted")
    assert len(events) == 1
    assert events[0]["payload"]["source"] == "launch_quota_hit"
    assert events[0]["payload"]["throttled_until"] == data["reviewer_quota"]["throttled_until"]


def test_resolve_head_error_text_and_exception_are_per_pr_failures(
    tmp_path: Path, fake_host: Callable[..., Any]
) -> None:
    def resolve(pr_number: int) -> tuple[str, str] | str:
        if pr_number == 7:
            return "branch missing on record"
        raise ValueError("bad head")

    app, launcher = _app(tmp_path, fake_host, prs=(7, 8))

    report = _run(app, _subjects(7, 8), _differences(resolve))

    assert launcher.requests == []
    assert report.failed == (
        {"pr": 7, "error": "branch missing on record"},
        {"pr": 8, "error": "ValueError: bad head"},
    )
    assert _record(app, 7)["review_dispatch_status"] == "review_dispatch_failed"
    assert _record(app, 8)["review_dispatch_error"] == "ValueError: bad head"


def test_prompt_is_checked_before_resolve_head(
    tmp_path: Path, fake_host: Callable[..., Any]
) -> None:
    calls: list[int] = []

    def resolve(pr_number: int) -> tuple[str, str]:
        calls.append(pr_number)
        if pr_number == 7:
            raise AssertionError("missing-prompt subject reached resolve_head")
        return _head(pr_number)

    app, _ = _app(tmp_path, fake_host, prs=(7, 8), prompts=(8,))

    report = _run(app, _subjects(7, 8), _differences(resolve))

    assert calls == [8]
    assert report.failed == ({"pr": 7, "error": "review-prompt.md not found"},)
    assert [row["pr"] for row in report.launched] == [8]


def test_local_shape_emits_review_dispatch_only_when_launched(
    tmp_path: Path, fake_host: Callable[..., Any]
) -> None:
    failed_app, _ = _app(tmp_path / "failed", fake_host, ["boom"])
    _run(failed_app, _subjects(7), _differences())
    assert _events(failed_app, "review_dispatch") == []

    launched_app, _ = _app(tmp_path / "launched", fake_host)
    _run(launched_app, _subjects(7), _differences())
    events = _events(launched_app, "review_dispatch")
    assert len(events) == 1
    assert events[0]["payload"]["launched"] == [7]
    assert events[0]["payload"]["local"] is True


def test_pr_shape_saves_and_emits_with_no_subjects(
    tmp_path: Path, fake_host: Callable[..., Any]
) -> None:
    app, _ = _app(tmp_path, fake_host, prs=())

    report = _run(app, [], _differences(event_shape=DispatchEventShape.PR))

    assert report.claimed == ()
    data = load_state(app.paths.state_file)
    assert data["generated_at"]
    assert _events(app, "review_dispatch_claim") == []
    events = _events(app, "review_dispatch")
    assert len(events) == 1
    assert events[0]["payload"]["launched"] == []
    assert events[0]["payload"]["failed"] == []
    assert events[0]["payload"]["quota_hit"] is False


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [(False, None), (True, 107)],
    ids=["not-asked", "asked"],
)
def test_issue_number_is_stamped_only_when_asked(
    tmp_path: Path, fake_host: Callable[..., Any], stamp: bool, expected: int | None
) -> None:
    app, _ = _app(tmp_path, fake_host)

    _run(app, _subjects(7), _differences(stamp_issue_number=stamp))

    record = _record(app, 7)
    if expected is None:
        assert "issue_number" not in record
    else:
        assert record["issue_number"] == expected


def test_dispatch_reviews_hands_pr_differences_to_the_shell(monkeypatch, tmp_path: Path) -> None:
    prs = [
        {
            "number": 100,
            "title": "Fix #10",
            "url": "https://example.test/pull/100",
            "headRefName": "agent/issue-10-fix",
            "baseRefName": "main",
            "headRefOid": "sha-100",
            "mergeStateStatus": "CLEAN",
            "body": "Closes #10",
            "labels": [],
            "isCrossRepository": False,
            "state": "OPEN",
        }
    ]
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, 100, "sha-100")
    calls: list[tuple[Any, Any]] = []

    def recorder(
        app_arg: OrchestratorApp,
        subjects: list[ReviewSubject],
        *,
        role_sel: Any,
        role_cfg: Any,
        differences: DispatchDifferences,
    ) -> DispatchReport:
        calls.append((subjects, differences))
        return DispatchReport(claimed=(), launched=(), failed=(), quota_hit=False)

    monkeypatch.setattr("charlie_work.workflow.run_reviewer_dispatch", recorder)

    result = app.dispatch_reviews()

    assert result.ok is True
    assert len(calls) == 1
    subjects, differences = calls[0]
    assert len(subjects) == 1
    assert subjects[0].pr_number == 100
    assert subjects[0].issue_number == 10
    assert differences.stamp_issue_number is True
    assert differences.quota is QuotaConsequence.REPO_BACKOFF
    assert differences.event_shape is DispatchEventShape.PR
