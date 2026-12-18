"""Sweep/outage/verdict arrange-and-drive helpers for Review claim cases.

These cases cover the Review claim write sites reached through
``_run_review_reap_sweeps`` and ``_reap_review_verdicts``. The dispatch and
packet cases live in ``tests/_review_claim_sites_driver.py``; this split keeps
both helpers under the file-size ratchet.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from _review_claim_sites_driver import (
    QUOTA_ERROR,
    SEED_CLAIM_INSTANTS,
    SEED_DISPATCHED_AT,
    SEED_PENDING_AT,
    SEED_STARTED_AT,
    ClaimSiteResult,
    _finish,
    _install_host,
    _remote_pr,
    _seed_remote_pr,
    events_during,
)
from _review_fixtures import (
    _dispatch_reviews_app,
    _make_dead_review_sidecar,
    _write_review_events,
    _write_review_packet,
)
from charlie_work.instrumentation import log_event
from charlie_work.review_deploy_interruption import SELF_DEPLOY_SUCCEEDED

SWEEP_NOW = datetime(2026, 2, 3, 12, 0, tzinfo=UTC)
PACKET_AGE = "2026-02-03T05:06:07Z"
PR = 100
ISSUE = 10
HEAD = "sha-100"


def _api_error_event(status: int = 500) -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "api_error_status": status,
            "terminal_reason": "api_error",
            "stop_reason": "stop_sequence",
        }
    )


def _sweep_app(tmp_path: Path, *, with_pr: bool = False):
    prs = [_remote_pr(PR, ISSUE, HEAD)] if with_pr else []
    app = _dispatch_reviews_app(tmp_path, prs=prs)
    _write_review_packet(tmp_path, PR, HEAD)
    return app


def _seed_dispatched(app, **overrides: Any) -> None:
    seed = {
        "review_dispatch_status": "review_dispatch_dispatched",
        "review_dispatch_pending_at": None,
        "review_dispatched_at": SEED_DISPATCHED_AT,
        "review_dispatch_failed_at": None,
        "reviewer_pid": 99999,
        "reviewer_process_start_time": 1.0,
        "review_dispatch_attempt_count": 1,
    }
    seed.update(overrides)
    _seed_remote_pr(app, PR, ISSUE, **seed)


def _run_sweep(
    tmp_path: Path,
    fake_host: Callable[..., Any],
    kinds: tuple[str, ...],
    *,
    log_text: str | None,
    seeds: dict[str, Any] | None = None,
    seeded_instants: set[str] | None = None,
) -> ClaimSiteResult:
    app = _sweep_app(tmp_path)
    reviews_dir = app._layout.reviews_dir
    if log_text is not None:
        _make_dead_review_sidecar(reviews_dir, PR, log_text, started_at=SEED_STARTED_AT)
    else:
        sidecar = _make_dead_review_sidecar(
            reviews_dir, PR, "seed log", started_at=SEED_STARTED_AT
        )
        Path(json.loads(sidecar.read_text(encoding="utf-8"))["log_path"]).unlink()
    _seed_dispatched(app, **(seeds or {}))
    _install_host(fake_host, [])
    events = events_during(app, lambda: app._run_review_reap_sweeps(SWEEP_NOW))
    seeded = set(SEED_CLAIM_INSTANTS) | set(seeded_instants or set())
    return _finish(app, (PR,), events, kinds, seeded)


def sweep_throttled_counted(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the throttled dead-Sidecar branch whose turn-limit work is counted."""
    return _run_sweep(
        tmp_path,
        fake_host,
        ("review_dispatch_stalled",),
        log_text=QUOTA_ERROR,
        seeds={
            "number": 0,
            "review_turn_limit_summary_posted": True,
            "review_miss_summary_posted": True,
        },
    )


def sweep_throttled_refund(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the throttled dead-Sidecar rollback/refund branch."""
    return _run_sweep(
        tmp_path,
        fake_host,
        ("review_dispatch_stalled",),
        log_text=QUOTA_ERROR,
        seeds={"review_turn_limit_summary_posted": False, "review_miss_summary_posted": True},
    )


def sweep_unreadable_counted(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the persistently unreadable-log counted-failure branch."""
    return _run_sweep(
        tmp_path,
        fake_host,
        ("review_dispatch_stalled",),
        log_text=None,
        seeds={"number": 0, "review_log_unreadable_streak": 3, "review_miss_summary_posted": True},
    )


def sweep_unreadable_refund(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the transient unreadable-log rollback/refund branch."""
    return _run_sweep(
        tmp_path,
        fake_host,
        ("review_dispatch_stalled",),
        log_text=None,
        seeds={"review_log_unreadable_streak": 0, "review_miss_summary_posted": True},
    )


def sweep_harness_auth_refund(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the harness-authentication rollback/refund branch."""
    fixture = Path(__file__).parent / "fixtures" / "claude_code_auth_failed_stream.jsonl"
    return _run_sweep(
        tmp_path,
        fake_host,
        ("review_dispatch_stalled",),
        log_text=fixture.read_text(encoding="utf-8"),
        seeds={"review_miss_summary_posted": True},
    )


def sweep_not_throttled(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the definitive non-throttle dead-Sidecar counted-failure branch."""
    return _run_sweep(
        tmp_path,
        fake_host,
        ("review_dispatch_stalled",),
        log_text="ordinary crash output, no throttle marker\n",
        seeds={"number": 0, "review_miss_summary_posted": True},
    )


def outage_within_bound(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the provider-api-error rollback/refund branch inside the bound."""
    return _run_sweep(
        tmp_path,
        fake_host,
        ("review_provider_outage", "review_dispatch_stalled"),
        log_text=_api_error_event(500),
        seeds={"review_api_error_streak": 0, "review_miss_summary_posted": True},
    )


def outage_past_bound(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the provider-api-error counted branch past the bound."""
    return _run_sweep(
        tmp_path,
        fake_host,
        ("review_provider_outage", "review_dispatch_stalled"),
        log_text=_api_error_event(500),
        seeds={"number": 0, "review_api_error_streak": 3, "review_miss_summary_posted": True},
    )


def sweep_stale_pending(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the Sidecar-less stale pending-claim branch."""
    app = _sweep_app(tmp_path)
    _seed_remote_pr(
        app,
        PR,
        ISSUE,
        review_dispatch_status="review_dispatch_pending",
        review_dispatch_pending_at=SEED_PENDING_AT,
        review_dispatched_at=SEED_DISPATCHED_AT,
        review_dispatch_failed_at=None,
    )
    _install_host(fake_host, [])
    events = events_during(app, lambda: app._run_review_reap_sweeps(SWEEP_NOW))
    return _finish(app, (PR,), events, ("review_dispatch_stalled",), SEED_CLAIM_INSTANTS)


def sweep_stale_dispatched(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the Sidecar-less stale dispatched-claim branch."""
    app = _sweep_app(tmp_path)
    _seed_remote_pr(
        app,
        PR,
        ISSUE,
        review_dispatch_status="review_dispatch_dispatched",
        review_dispatch_pending_at=SEED_PENDING_AT,
        review_dispatched_at=SEED_DISPATCHED_AT,
        review_dispatch_failed_at=None,
        reviewer_pid=99999,
        reviewer_process_start_time=1.0,
    )
    _install_host(fake_host, [])
    events = events_during(app, lambda: app._run_review_reap_sweeps(SWEEP_NOW))
    return _finish(app, (PR,), events, ("review_dispatch_stalled",), SEED_CLAIM_INSTANTS)


def sweep_unclaimed_packet(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the stale never-claimed review-packet branch."""
    app = _sweep_app(tmp_path)
    prompt_path = app.paths.prs / f"pr-{PR}" / "review-prompt.md"
    packet_dt = datetime.fromisoformat(PACKET_AGE.replace("Z", "+00:00"))
    epoch = packet_dt.timestamp()
    os.utime(prompt_path, (epoch, epoch))
    _seed_remote_pr(
        app,
        PR,
        ISSUE,
        number=0,
        status="reviewing",
        review_dispatch_status=None,
        prompt_path=str(prompt_path),
        decision_path=str(app.paths.prs / f"pr-{PR}" / "review-decision.json"),
    )
    _install_host(fake_host, [])
    events = events_during(app, lambda: app._run_review_reap_sweeps(SWEEP_NOW))
    return _finish(
        app,
        (PR,),
        events,
        ("review_dispatch_stalled",),
        set(SEED_CLAIM_INSTANTS) | {PACKET_AGE},
    )


def _reap_app(tmp_path: Path) -> tuple[Any, Path]:
    app = _sweep_app(tmp_path, with_pr=True)
    return app, app._layout.reviews_dir


def _run_verdict_reap(
    tmp_path: Path,
    fake_host: Callable[..., Any],
    log_text: str,
    kinds: tuple[str, ...],
    *,
    seeds: dict[str, Any] | None = None,
    events_turns: int | None = None,
) -> ClaimSiteResult:
    app, reviews_dir = _reap_app(tmp_path)
    _make_dead_review_sidecar(reviews_dir, PR, log_text, started_at=SEED_STARTED_AT)
    if events_turns is not None:
        _write_review_events(reviews_dir, PR, turns=events_turns, tool_calls=3)
    _seed_dispatched(app, **(seeds or {}))
    _install_host(fake_host, [])
    events = events_during(app, lambda: app._reap_review_verdicts(reviews_dir))
    return _finish(app, (PR,), events, kinds, SEED_CLAIM_INSTANTS)


def verdict_missed_turn_limit(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive the turn-limit verdict-miss write in ``_reap_review_verdicts``."""
    return _run_verdict_reap(
        tmp_path,
        fake_host,
        "analysis text without a verdict block\n",
        ("review_verdict_missed",),
        seeds={
            "review_turn_limit_summary_posted": False,
            "review_miss_summary_posted": False,
            "review_turn_limit_miss_streak": 1,
        },
        events_turns=40,
    )


def verdict_recorded(tmp_path: Path, fake_host: Callable[..., Any]) -> ClaimSiteResult:
    """Drive ``record_verdict`` through ``_reap_review_verdicts``."""
    verdict_log = (
        "Final verdict:\n```json\n{\n"
        '  "decision": "request_changes",\n'
        '  "summary": "fix the edge case",\n'
        '  "required_changes": ["add null check"]\n'
        "}\n```\n"
    )
    return _run_verdict_reap(
        tmp_path,
        fake_host,
        verdict_log,
        ("record_review",),
        seeds={
            "number": 0,
            "review_dispatch_attempt_count": 2,
            "review_turn_limit_miss_streak": 2,
            "review_log_unreadable_streak": 2,
            "review_api_error_streak": 2,
        },
    )


def deploy_interrupted(
    tmp_path: Path, fake_host: Callable[..., Any], monkeypatch: Any
) -> ClaimSiteResult:
    """Drive the deploy-interrupted rollback/refund in ``_reap_review_verdicts``."""
    app, reviews_dir = _reap_app(tmp_path)
    _make_dead_review_sidecar(reviews_dir, PR, "no verdict\n", started_at=SEED_STARTED_AT)
    _write_review_events(reviews_dir, PR, turns=3, tool_calls=2)
    _seed_dispatched(
        app,
        review_dispatch_attempt_count=2,
        review_turn_limit_miss_streak=7,
        review_turn_limit_summary_posted=False,
        review_miss_summary_posted=False,
    )
    deploy_state = tmp_path / "daemon" / "state.json"
    deploy_state.parent.mkdir()
    log_event(deploy_state, SELF_DEPLOY_SUCCEEDED, {"ok": True, "changed": True})
    monkeypatch.setattr(
        "charlie_work.orchestration.misc_review_verdicts.self_deploy_state_path",
        lambda: deploy_state,
    )
    _install_host(fake_host, [])
    events = events_during(app, lambda: app._reap_review_verdicts(reviews_dir))
    return _finish(app, (PR,), events, ("review_interrupted_by_deploy",), SEED_CLAIM_INSTANTS)
