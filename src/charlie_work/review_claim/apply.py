"""The Reviewer dispatch apply shell: claim, launch, and settle.

The shell owns the two-phase dispatch protocol shared by the PR and Local
paths: pending claims are saved under one state lock, launches run outside
that lock, and the outcome is settled under a second lock. Everything the two
paths do differently is supplied as one frozen :class:`DispatchDifferences`
value. The module deliberately does not import ``charlie_work.workflow``;
its callers pass the app and the resolved role configuration.
"""

from __future__ import annotations

import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import charlie_work.state as state
from charlie_work import claude_code, review_interdiff, review_turn_cap, role_selection
from charlie_work import stalled_review_reap, throttle_signatures
from charlie_work.github import GitHubError
from charlie_work.review_claim.decide import step
from charlie_work.review_claim.model import Claimed, LaunchAbandoned, LaunchFailed, Launched

__all__ = [
    "DispatchDifferences",
    "DispatchEventShape",
    "DispatchReport",
    "QuotaConsequence",
    "ReviewSubject",
    "run_reviewer_dispatch",
]


class QuotaConsequence(StrEnum):
    """What a launch-time throttle or quota tail means on this path."""

    REPO_BACKOFF = "repo_backoff"
    LEDGER_ONLY = "ledger_only"


class DispatchEventShape(StrEnum):
    """The path's permanent ``review_dispatch`` Event payload shape."""

    PR = "pr"
    LOCAL = "local"


@dataclass(frozen=True)
class DispatchDifferences:
    """Every way one Reviewer dispatch path differs from the other."""

    resolve_head: Callable[[int], tuple[str, str] | str]
    stamp_issue_number: bool
    quota: QuotaConsequence
    event_shape: DispatchEventShape
    event_extras: Mapping[str, Any]

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_extras", types.MappingProxyType(dict(self.event_extras)))


@dataclass(frozen=True)
class ReviewSubject:
    """One PR selected for Reviewer dispatch."""

    pr_number: int
    issue_number: int | None


@dataclass(frozen=True)
class DispatchReport:
    """What one dispatch batch did, as values."""

    claimed: tuple[int, ...]
    launched: tuple[Mapping[str, Any], ...]
    failed: tuple[Mapping[str, Any], ...]
    quota_hit: bool


def _claim_subjects(
    app: Any,
    subjects: Sequence[ReviewSubject],
    role_cfg: Any,
    differences: DispatchDifferences,
) -> tuple[dict[int, str], dict[int, int], dict[int, dict[str, Any]]]:
    """Take pending claims and resolve each launch fact exactly once."""
    subject_numbers = [subject.pr_number for subject in subjects]
    resolved_efforts: dict[int, str] = {}
    resolved_turn_caps: dict[int, int] = {}
    resolved_round_info: dict[int, dict[str, Any]] = {}
    review_effort_assignments: list[dict[str, Any]] = []
    claim_stamp = state.utc_now()
    with state.state_lock(app.paths.state_file):
        data = state.load_state(app.paths.state_file)
        for subject in subjects:
            pr_number = subject.pr_number
            record = data["prs"].get(str(pr_number), {})
            review_effort_used, review_effort_arm = claude_code.resolve_review_effort(
                pr_number, role_cfg.reviewer, app.config.claude_code
            )
            resolved_efforts[pr_number] = review_effort_used
            round_info = review_interdiff.round_info_from_record(record)
            resolved_round_info[pr_number] = round_info
            resolved_cap = review_turn_cap.resolve_review_turn_cap(
                review_interdiff.base_turn_cap(record, app.config.review_dispatch),
                app._read_packet_turn_cap_multiplier(pr_number),
                int(record.get("review_turn_limit_miss_streak", 0)),
                app.config.review_dispatch,
            )
            resolved_turn_caps[pr_number] = resolved_cap
            change = step(
                record,
                Claimed(
                    at=claim_stamp,
                    issue_number=None,
                    effort_arm=review_effort_arm,
                    effort_used=review_effort_used,
                    turn_cap=resolved_cap,
                ),
            )
            claimed = change.over(record)
            claimed["number"] = pr_number
            if differences.stamp_issue_number:
                claimed["issue_number"] = subject.issue_number
            data["prs"][str(pr_number)] = claimed
            review_effort_assignments.append(
                {
                    "pr_number": pr_number,
                    "review_effort_arm": review_effort_arm,
                    "review_effort_used": review_effort_used,
                    "review_turn_cap": resolved_cap,
                    **round_info,
                }
            )
        if subjects:
            if differences.event_shape is DispatchEventShape.PR:
                data = app.write_gate.append_event(
                    data,
                    "review_dispatch_claim",
                    {
                        "pr_numbers": subject_numbers,
                        "count": len(subject_numbers),
                        "review_effort_assignments": review_effort_assignments,
                        **differences.event_extras,
                    },
                )
            else:
                data = app.write_gate.append_event(
                    data,
                    "review_dispatch_claim",
                    {
                        "pr_numbers": subject_numbers,
                        "count": len(subject_numbers),
                        "local": True,
                        "review_round_kinds": review_interdiff.round_kinds_for(
                            data["prs"], subject_numbers
                        ),
                    },
                )
        app.write_gate.save_state(data)
    return resolved_efforts, resolved_turn_caps, resolved_round_info


def _settle_subjects(
    app: Any,
    subjects: Sequence[ReviewSubject],
    *,
    role_sel: Any,
    differences: DispatchDifferences,
    launched: Sequence[Mapping[str, Any]],
    failed: Sequence[Mapping[str, Any]],
    quota_hit: bool,
    quota_hit_error: str | None,
    resolved_round_info: Mapping[int, Mapping[str, Any]],
) -> None:
    """Settle every claim under the second lock and emit the path's Event."""
    with state.state_lock(app.paths.state_file):
        data = state.load_state(app.paths.state_file)
        launched_by_pr = {int(x["pr"]): x for x in launched}
        failed_by_pr = {int(x["pr"]): x for x in failed}
        for subject in subjects:
            pr_number = subject.pr_number
            record = data["prs"].get(str(pr_number), {})
            if pr_number in launched_by_pr:
                info = launched_by_pr[pr_number]
                change = step(
                    record,
                    Launched(
                        at=state.utc_now(),
                        pid=int(info["pid"]),
                        process_start_time=info["process_start_time"],
                    ),
                )
                settled = change.over(record)
                settled["number"] = pr_number
                if differences.stamp_issue_number:
                    settled["issue_number"] = subject.issue_number
                data["prs"][str(pr_number)] = settled
            elif pr_number in failed_by_pr:
                info = failed_by_pr[pr_number]
                change = step(
                    record,
                    LaunchFailed(at=state.utc_now(), error=str(info["error"])),
                )
                settled = change.over(record)
                settled["number"] = pr_number
                if differences.stamp_issue_number:
                    settled["issue_number"] = subject.issue_number
                data["prs"][str(pr_number)] = settled
            else:
                data["prs"][str(pr_number)] = step(record, LaunchAbandoned()).over(record)

        if quota_hit and differences.quota is QuotaConsequence.REPO_BACKOFF:
            now_dt = app.host.clock.now()
            reset_at = (
                throttle_signatures.parse_reset_clock_time(quota_hit_error, now_dt)
                if quota_hit_error
                else None
            )
            data, quota_record = stalled_review_reap._set_reviewer_quota_exhausted_with_backoff(
                data,
                app.config,
                now_dt,
                reset_at=reset_at,
                adapter_kind=role_selection.selection_adapter_kind(role_sel),
                harness=role_sel.entry.harness if role_sel.entry is not None else None,
                model=role_sel.entry.model if role_sel.entry is not None else None,
            )
            role_selection.record_launch_quota_hit(role_sel, quota_record.get("throttled_until"))
            data = app.write_gate.append_event(
                data,
                "review_quota_exhausted",
                {
                    "throttled_until": quota_record.get("throttled_until"),
                    "probe_after": quota_record.get("probe_after"),
                    "reset_at": quota_record.get("reset_at"),
                    "consecutive_probe_failures": quota_record.get("consecutive_probe_failures"),
                    "source": "launch_quota_hit",
                },
            )

        launched_prs = [int(x["pr"]) for x in launched]
        failed_prs = [int(x["pr"]) for x in failed]
        if differences.event_shape is DispatchEventShape.PR:
            data = app.write_gate.append_event(
                data,
                "review_dispatch",
                {
                    "launched": launched_prs,
                    "failed": failed_prs,
                    "quota_hit": quota_hit,
                    "review_round_kinds": {
                        str(pr): info["review_round_kind"]
                        for pr, info in resolved_round_info.items()
                    },
                    "review_interdiff_counts": {
                        str(pr): {
                            "files": info["review_interdiff_files"],
                            "lines": info["review_interdiff_lines"],
                        }
                        for pr, info in resolved_round_info.items()
                    },
                    **differences.event_extras,
                },
            )
        elif launched:
            data = app.write_gate.append_event(
                data,
                "review_dispatch",
                {
                    "pr_numbers": sorted(launched_prs),
                    "local": True,
                    "launched": launched_prs,
                    "failed": failed_prs,
                    "quota_hit": quota_hit,
                },
            )
        app.write_gate.save_state(data)


def run_reviewer_dispatch(
    app: Any,
    subjects: Sequence[ReviewSubject],
    *,
    role_sel: Any,
    role_cfg: Any,
    differences: DispatchDifferences,
) -> DispatchReport:
    """Claim, launch, and settle one selected Reviewer batch.

    The caller guarantees that the fleet review lock is realized and clamped
    and that the pass is not a dry run. Per-PR problems are failure values in
    the report, never raises, and no Reviewer process is ever waited on here.
    """
    subjects = tuple(subjects)
    resolved_efforts, resolved_turn_caps, resolved_round_info = _claim_subjects(
        app, subjects, role_cfg, differences
    )
    reviews_dir = app._layout.reviews_dir
    reviewer_harness = role_cfg.reviewer.harness
    reviewer_adapter_settings = app._adapter_settings(adapter=reviewer_harness)
    launched: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    quota_hit = False
    quota_hit_error: str | None = None
    for subject in subjects:
        pr_number = subject.pr_number
        pr_dir = app.paths.prs / f"pr-{pr_number}"
        prompt_path = pr_dir / "review-prompt.md"
        try:
            if not prompt_path.exists():
                failed.append({"pr": pr_number, "error": "review-prompt.md not found"})
                continue
            resolved_head = differences.resolve_head(pr_number)
            if isinstance(resolved_head, str):
                failed.append({"pr": pr_number, "error": resolved_head})
                continue
            branch, head_sha = resolved_head
            prompt_text = prompt_path.read_text(encoding="utf-8")
            launch_record = app.host.launch.launch(
                reviewer_harness,
                pr_number=pr_number,
                branch=branch,
                prompt_path=prompt_path,
                prompt_text=prompt_text,
                head_sha=head_sha,
                repo_root=app.repo_root,
                reviews_dir=reviews_dir,
                review_checkouts=app._layout.review_checkouts,
                legacy_review_checkouts=app._layout.legacy_review_checkouts,
                config=role_cfg,
                worker_env=reviewer_adapter_settings.worker_env,
                materialize_dirs=app.config.dispatch.materialize_dirs,
                resolved_review_effort=resolved_efforts.get(pr_number),
                max_turns_override=resolved_turn_caps.get(pr_number),
                model_override=role_cfg.reviewer.model or None,
                api_worker_config=reviewer_adapter_settings.api_worker_config,
            )
            if launch_record.error or launch_record.pid is None:
                error_text = launch_record.error or "launch returned no pid"
                if launch_record.error and (
                    throttle_signatures.match_throttle_tail(
                        launch_record.error,
                        app.config.runtime.throttle_error_markers,
                    )[0]
                    or throttle_signatures.match_quota_tail(
                        launch_record.error,
                        app.config.runtime.quota_error_markers,
                    )
                ):
                    quota_hit = True
                    quota_hit_error = launch_record.error
                    if differences.quota is QuotaConsequence.LEDGER_ONLY:
                        role_selection.record_error_quota_hit(
                            role_sel,
                            launch_record.error,
                            app.config,
                            source="local_launch_quota_hit",
                        )
                    break
                failed.append({"pr": pr_number, "error": error_text})
            else:
                launched.append(
                    {
                        "pr": pr_number,
                        "issue": subject.issue_number,
                        "pid": launch_record.pid,
                        "process_start_time": launch_record.process_start_time,
                    }
                )
        except (OSError, GitHubError, ValueError) as exc:
            failed.append({"pr": pr_number, "error": f"{type(exc).__name__}: {exc}"})
    role_selection.after_review_launch(
        reviews_dir, app.write_gate, role_sel, [x["pr"] for x in launched]
    )
    _settle_subjects(
        app,
        subjects,
        role_sel=role_sel,
        differences=differences,
        launched=launched,
        failed=failed,
        quota_hit=quota_hit,
        quota_hit_error=quota_hit_error,
        resolved_round_info=resolved_round_info,
    )
    return DispatchReport(
        claimed=tuple(subject.pr_number for subject in subjects),
        launched=tuple(launched),
        failed=tuple(failed),
        quota_hit=quota_hit,
    )
