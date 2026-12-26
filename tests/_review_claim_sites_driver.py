"""Arrange-and-drive helpers for the Review claim characterization cases.

A Review claim (CONTEXT.md) is the cluster of dispatch fields on a PR record.
These helpers drive each PR-path and Local-path write site through its real
entry point and return normalized claim projections plus the Events emitted
during the drive, so ``test_review_claim_sites.py`` can pin today's behaviour.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterable

from _local_lane_fixtures import _git, _init_repo, _local_config, _make_branch, _parked_issue
from _review_fixtures import (
    _dispatch_reviews_app,
    _fake_claude_worker_record,
    _write_review_packet,
)
from charlie_work.host.fakes import FakeClock, FakeProcessProbe, FakeReviewLauncher
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

ABSENT = "<absent>"
NOW = "<now>"

CLAIM_KEYS = (
    "review_dispatch_status",
    "review_dispatch_pending_at",
    "review_dispatched_at",
    "review_dispatch_failed_at",
    "reviewer_pid",
    "reviewer_process_start_time",
    "review_dispatch_attempt_count",
    "review_dispatch_attempt_last_head",
    "review_turn_limit_miss_streak",
    "review_log_unreadable_streak",
    "review_api_error_streak",
    "review_turn_limit_summary_posted",
    "review_miss_summary_posted",
    "review_dispatch_error",
    "review_effort_arm",
    "review_effort_used",
    "review_turn_cap",
    "review_reaped_for",
    "number",
    "issue_number",
    "status",
)

SEED_PENDING_AT = "2026-02-03T04:05:06Z"
SEED_DISPATCHED_AT = "2026-02-03T04:06:07Z"
SEED_FAILED_AT = "2026-02-03T04:07:08Z"
SEED_STARTED_AT = "2026-02-03T03:04:05Z"
SEED_CLAIM_INSTANTS = {SEED_PENDING_AT, SEED_DISPATCHED_AT, SEED_FAILED_AT, SEED_STARTED_AT}

REMOTE_PR = 100
REMOTE_ISSUE = 10
REMOTE_HEAD = "sha-100"
QUOTA_ERROR = "You've hit your session limit · resets 4:40pm (America/Los_Angeles)"
PLAIN_LAUNCH_ERROR = "synthetic launch failure"


@dataclass(frozen=True)
class ClaimSiteResult:
    """The normalized observation of one arranged write-site drive."""

    claims: dict[str, dict[str, Any]]
    events: list[tuple[str, dict[str, Any]]]
    context: dict[str, Any] = field(default_factory=dict)


def _iso_instant(value: str) -> bool:
    if "T" not in value:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def normalize_instants(value: Any, seeded_instants: Iterable[str] = ()) -> Any:
    """Normalize unseeded ISO-8601 instants recursively to ``<now>``."""
    seeded = set(seeded_instants)
    if isinstance(value, str):
        return NOW if value not in seeded and _iso_instant(value) else value
    if isinstance(value, list):
        return [normalize_instants(item, seeded) for item in value]
    if isinstance(value, tuple):
        return tuple(normalize_instants(item, seeded) for item in value)
    if isinstance(value, dict):
        return {key: normalize_instants(item, seeded) for key, item in value.items()}
    return value


def claim_projection(
    record: dict[str, Any], *, seeded_instants: Iterable[str] = ()
) -> dict[str, Any]:
    """The record restricted to CLAIM_KEYS; a missing key is ``<absent>``."""
    return {
        key: normalize_instants(record.get(key, ABSENT), seeded_instants) for key in CLAIM_KEYS
    }


def events_during(
    app: OrchestratorApp, drive: Callable[[], Any]
) -> list[tuple[str, dict[str, Any]]]:
    """Run ``drive()`` and return the ``(kind, payload)`` Events it appended."""
    before = len(load_state(app.paths.state_file).get("events", []))
    drive()
    events = load_state(app.paths.state_file).get("events", [])[before:]
    return [(event.get("kind"), dict(event.get("payload") or {})) for event in events]


def _finish(
    app: OrchestratorApp,
    pr_numbers: Iterable[int],
    events: list[tuple[str, dict[str, Any]]],
    kinds: Iterable[str],
    seeded_instants: Iterable[str],
    *,
    context: dict[str, Any] | None = None,
    claims: dict[str, dict[str, Any]] | None = None,
) -> ClaimSiteResult:
    wanted = set(kinds)
    seeded = set(seeded_instants)
    if claims is None:
        state = load_state(app.paths.state_file)
        claims = {
            str(number): claim_projection(
                state.get("prs", {}).get(str(number), {}), seeded_instants=seeded
            )
            for number in pr_numbers
        }
    normalized_events = [
        (kind, normalize_instants(payload, seeded)) for kind, payload in events if kind in wanted
    ]
    clean_context = dict(context or {})
    clean_context.pop("app", None)
    return ClaimSiteResult(claims, normalized_events, clean_context)


def _install_host(fake_host: Callable[..., Any], outcomes: list[Any]) -> None:
    fake_host(
        clock=FakeClock(datetime(2026, 2, 3, 12, 0, tzinfo=UTC)),
        probe=FakeProcessProbe(),
        launch=FakeReviewLauncher(outcomes),
    )


def _remote_pr(
    number: int = REMOTE_PR, issue: int = REMOTE_ISSUE, head: str = REMOTE_HEAD
) -> dict:
    return {
        "number": number,
        "title": f"Fix #{issue}",
        "url": f"https://example.test/pull/{number}",
        "headRefName": f"agent/issue-{issue}-fix",
        "baseRefName": "main",
        "headRefOid": head,
        "mergeStateStatus": "CLEAN",
        "body": f"Closes #{issue}",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
    }


def _seed_remote_pr(
    app: OrchestratorApp,
    pr_number: int = REMOTE_PR,
    issue: int = REMOTE_ISSUE,
    *,
    drop_keys: tuple[str, ...] = (),
    **overrides: Any,
) -> None:
    record = {
        "number": pr_number,
        "issue_number": issue,
        "status": "reviewing",
        "review_dispatch_status": None,
        "review_dispatch_pending_at": SEED_PENDING_AT,
        "review_dispatched_at": SEED_DISPATCHED_AT,
        "review_dispatch_failed_at": SEED_FAILED_AT,
        "reviewer_pid": 777,
        "reviewer_process_start_time": 77.0,
        "review_dispatch_attempt_count": 1,
        "review_dispatch_attempt_last_head": "seed-head",
        "review_turn_limit_miss_streak": 0,
        "review_log_unreadable_streak": 2,
        "review_api_error_streak": 2,
        "review_turn_limit_summary_posted": True,
        "review_miss_summary_posted": True,
        "review_dispatch_error": "seed error",
        "review_effort_arm": "seed-arm",
        "review_effort_used": "seed-effort",
        "review_turn_cap": 999,
        "review_reaped_for": "seed-reaped",
    }
    record.update(overrides)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        merged = {**state["prs"].get(str(pr_number), {}), **record}
        for key in drop_keys:
            merged.pop(key, None)
        state["prs"][str(pr_number)] = merged
        save_state(app.paths.state_file, state)


def _remote_app(
    tmp_path: Path, pr_numbers: tuple[int, ...] = (REMOTE_PR,), heads: dict[int, str] | None = None
) -> OrchestratorApp:
    prs = []
    for offset, number in enumerate(pr_numbers):
        issue = REMOTE_ISSUE + offset
        head = (heads or {}).get(number, f"sha-{number}")
        prs.append(_remote_pr(number, issue, head))
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    for pr in prs:
        _write_review_packet(tmp_path, int(pr["number"]), str(pr["headRefOid"]))
    return app


def _capturing_success(app: OrchestratorApp, inside: dict[str, dict[str, Any]]) -> Callable:
    def outcome(_harness: str, kwargs: dict[str, Any]) -> Any:
        state = load_state(app.paths.state_file)
        number = int(kwargs["pr_number"])
        inside[str(number)] = dict(state.get("prs", {}).get(str(number), {}))
        return _fake_claude_worker_record(number, str(kwargs.get("branch") or ""))

    return outcome


def _successful_launch(_harness: str, kwargs: dict[str, Any]) -> Any:
    return _fake_claude_worker_record(int(kwargs["pr_number"]), str(kwargs.get("branch") or ""))


def _run_remote_dispatch(
    tmp_path: Path,
    fake_host: Callable[..., Any],
    outcomes: list[Any],
    kinds: tuple[str, ...],
    *,
    pr_numbers: tuple[int, ...] = (REMOTE_PR,),
    seeds: dict[int, dict[str, Any]] | None = None,
    observe_inside: bool = False,
) -> ClaimSiteResult:
    app = _remote_app(tmp_path, pr_numbers)
    for index, number in enumerate(pr_numbers):
        seed = {"number": 0, **(seeds or {}).get(number, {})}
        _seed_remote_pr(app, number, REMOTE_ISSUE + index, drop_keys=("issue_number",), **seed)
    inside: dict[str, dict[str, Any]] = {}
    launcher_outcomes = list(outcomes)
    if observe_inside:
        launcher_outcomes[0] = _capturing_success(app, inside)
    _install_host(fake_host, launcher_outcomes)
    events = events_during(app, app.dispatch_reviews)
    claims = None
    if observe_inside:
        claims = {
            str(number): claim_projection(record, seeded_instants=SEED_CLAIM_INSTANTS)
            for number, record in inside.items()
        }
    return _finish(
        app,
        pr_numbers,
        events,
        kinds,
        SEED_CLAIM_INSTANTS,
        claims=claims,
    )


def pr_pending_claim(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the PR path's pending Review claim and observe it inside launch."""
    return _run_remote_dispatch(
        tmp_path, fake_host, [None], ("review_dispatch_claim",), observe_inside=True
    )


def pr_dispatched(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the PR path's dispatched settle."""
    return _run_remote_dispatch(tmp_path, fake_host, [_successful_launch], ("review_dispatch",))


def pr_failed(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the PR path's plain launch-failure settle."""
    return _run_remote_dispatch(tmp_path, fake_host, [PLAIN_LAUNCH_ERROR], ("review_dispatch",))


def pr_quota_refund(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the PR path's quota-hit rollback/refund of both pending claims."""
    return _run_remote_dispatch(
        tmp_path,
        fake_host,
        [QUOTA_ERROR],
        ("review_quota_exhausted", "review_dispatch"),
        pr_numbers=(100, 101),
    )


def _run_remote_cap(
    tmp_path: Path, fake_host: Callable[..., Any], seed: dict[str, Any]
) -> ClaimSiteResult:
    app = _remote_app(tmp_path)
    _seed_remote_pr(app, **seed)
    _install_host(fake_host, [])
    events = events_during(app, app.dispatch_reviews)
    result = _finish(
        app, (REMOTE_PR,), events, ("review_dispatch_escalated",), SEED_CLAIM_INSTANTS
    )
    record = load_state(app.paths.state_file)["prs"][str(REMOTE_PR)]
    result.context["escalation_reason"] = record.get("escalation_reason")
    return result


def pr_cap_attempts(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the PR path's max-attempts cap Escalation write."""
    return _run_remote_cap(tmp_path, fake_host, {"review_dispatch_attempt_count": 3})


def pr_cap_turn_limit(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the PR path's consecutive-turn-limit-miss cap Escalation write."""
    return _run_remote_cap(tmp_path, fake_host, {"review_turn_limit_miss_streak": 3})


def run_review_packet(tmp_path: Path, *, same_head: bool) -> ClaimSiteResult:
    """Drive ``review()``'s issue-1351 same-head/new-head Review claim writes."""
    app = _dispatch_reviews_app(tmp_path, prs=None)
    app.gh.issues = [
        {
            "number": 123,
            "title": "Fix search",
            "url": "https://example.test/issues/123",
            "body": "Search is broken",
            "labels": [{"name": "automated-ready"}],
            "state": "OPEN",
        }
    ]
    head = "sha-abc123"
    _seed_remote_pr(
        app,
        456,
        123,
        drop_keys=("issue_number",),
        number=0,
        status="request_changes",
        review_dispatch_attempt_count=2,
        review_dispatch_attempt_last_head=head if same_head else "sha-old",
        review_turn_limit_miss_streak=1,
        review_log_unreadable_streak=2,
        review_api_error_streak=2,
    )
    events = events_during(app, lambda: app.review(456))
    return _finish(app, (456,), events, (), SEED_CLAIM_INSTANTS, context={"head": head})


def review_same_head(tmp_path: Path) -> ClaimSiteResult:
    return run_review_packet(tmp_path, same_head=True)


def review_new_head(tmp_path: Path) -> ClaimSiteResult:
    return run_review_packet(tmp_path, same_head=False)


def _local_app(
    tmp_path: Path, numbers: tuple[int, ...] = (7,)
) -> tuple[OrchestratorApp, dict[int, str]]:
    repo = tmp_path / "localrepo"
    repo.mkdir()
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    config = _local_config(repo, issues_dir, review_dispatch={"max_local_review_processes": 0})
    gh = LocalFileGitHub(repo_root=repo, issues_dir=issues_dir)
    paths = runtime_paths(repo, config.runtime.state_dir)
    app = OrchestratorApp(repo, paths, config, gh, fleet_dir_override=str(tmp_path / "fleet"))
    heads = {}
    for number in numbers:
        heads[number] = _make_branch(
            repo, f"agent/issue-{number}-x", f"f{number}.py", f"x = {number}\n"
        )
        _git(repo, "checkout", "main")
        _parked_issue(app, issues_dir, number, f"agent/issue-{number}-x")
    app._local_review_packets()
    return app, heads


def run_local_packet(tmp_path: Path, *, same_head: bool) -> ClaimSiteResult:
    """Drive the Local packet builder's issue-1351 Review claim writes."""
    app, heads = _local_app(tmp_path)
    head = heads[7]
    _seed_remote_pr(
        app,
        7,
        7,
        drop_keys=("issue_number",),
        number=0,
        status="request_changes",
        review_dispatch_attempt_count=2,
        review_dispatch_attempt_last_head=head if same_head else "sha-old",
        review_turn_limit_miss_streak=1,
        review_log_unreadable_streak=2,
        review_api_error_streak=2,
    )
    # Remove the packet prompt so the second pass rebuilds this same head;
    # otherwise the packet-current skip never reaches the write site.
    (app.paths.prs / "pr-7" / "review-prompt.md").unlink()
    events = events_during(app, app._local_review_packets)
    return _finish(app, (7,), events, (), SEED_CLAIM_INSTANTS, context={"head": head})


def local_packet_same_head(tmp_path: Path) -> ClaimSiteResult:
    return run_local_packet(tmp_path, same_head=True)


def local_packet_new_head(tmp_path: Path) -> ClaimSiteResult:
    return run_local_packet(tmp_path, same_head=False)


def _run_local_dispatch(
    tmp_path: Path,
    fake_host: Callable[..., Any],
    outcomes: list[Any],
    kinds: tuple[str, ...],
    *,
    numbers: tuple[int, ...] = (7,),
    seeds: dict[int, dict[str, Any]] | None = None,
    observe_inside: bool = False,
) -> ClaimSiteResult:
    app, heads = _local_app(tmp_path, numbers)
    for number in numbers:
        seed = {"number": 0, **(seeds or {}).get(number, {})}
        _seed_remote_pr(app, number, number, drop_keys=("issue_number",), **seed)
    inside: dict[str, dict[str, Any]] = {}
    launcher_outcomes = list(outcomes)
    if observe_inside:
        launcher_outcomes[0] = _capturing_success(app, inside)
    _install_host(fake_host, launcher_outcomes)
    events = events_during(app, app._local_dispatch_reviewers)
    claims = None
    if observe_inside:
        claims = {
            str(number): claim_projection(record, seeded_instants=SEED_CLAIM_INSTANTS)
            for number, record in inside.items()
        }
    return _finish(
        app,
        numbers,
        events,
        kinds,
        SEED_CLAIM_INSTANTS,
        context={
            "heads": heads,
            "reviewer_quota": load_state(app.paths.state_file).get("reviewer_quota", ABSENT),
        },
        claims=claims,
    )


def local_pending_claim(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the Local path's pending Review claim and observe it inside launch."""
    return _run_local_dispatch(
        tmp_path, fake_host, [None], ("review_dispatch_claim",), observe_inside=True
    )


def local_dispatched(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the Local path's dispatched settle."""
    return _run_local_dispatch(tmp_path, fake_host, [_successful_launch], ("review_dispatch",))


def local_failed(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the Local path's plain launch-failure settle."""
    return _run_local_dispatch(tmp_path, fake_host, [PLAIN_LAUNCH_ERROR], ("review_dispatch",))


def local_quota_refund(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the Local path's quota-hit rollback/refund after one launch."""
    return _run_local_dispatch(
        tmp_path,
        fake_host,
        [_successful_launch, QUOTA_ERROR],
        ("review_dispatch",),
        numbers=(7, 8),
    )


def _run_local_cap(
    tmp_path: Path, fake_host: Callable[..., Any], seed: dict[str, Any]
) -> ClaimSiteResult:
    app, heads = _local_app(tmp_path)
    _seed_remote_pr(app, 7, 7, **seed)
    _install_host(fake_host, [])
    events = events_during(app, app._local_dispatch_reviewers)
    result = _finish(app, (7,), events, ("review_dispatch_escalated",), SEED_CLAIM_INSTANTS)
    record = load_state(app.paths.state_file)["prs"]["7"]
    result.context.update({"escalation_reason": record.get("escalation_reason"), "heads": heads})
    return result


def local_cap_attempts(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the Local path's max-attempts cap Escalation write."""
    return _run_local_cap(tmp_path, fake_host, {"review_dispatch_attempt_count": 3})


def local_cap_turn_limit(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the Local path's consecutive-turn-limit-miss cap Escalation write."""
    return _run_local_cap(tmp_path, fake_host, {"review_turn_limit_miss_streak": 3})
