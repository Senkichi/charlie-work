"""Stale Collect-only gate failures waived by a later operator exemption label.

The gate reads the exemption label when its job executes. A failed run that
started before the label was applied is therefore evidence about an older
repository state, not about the current one. This module is the single
decision/apply seam for that case at review()'s janitor CI-failure gate: it
requests the run's failed jobs once per head and label application, excludes
the stale check from that pass while the re-run is pending, and otherwise
leaves the ordinary CI-failure path untouched.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .checks import _run_id_from_link, summarize_checks
from .collect_only_gate import COLLECT_ONLY_GATE_CHECK_NAME
from .github import label_names
from .host.clock import format_utc
from .infra_rerun_refusal import is_rerun_already_running
from .iso_timestamp import parse_iso_timestamp
from .state import load_state, state_lock

if TYPE_CHECKING:
    from .config import OrchestratorConfig
    from .github import GitHubLike
    from .write_gate import WriteGate

COLLECT_GATE_EXEMPTION_RERUN_TRIGGERED = "collect_gate_exemption_rerun_triggered"
COLLECT_GATE_EXEMPTION_RERUN_FAILED = "collect_gate_exemption_rerun_failed"
COLLECT_GATE_EXEMPTION_RERUN_UNPROVEN_TERMINAL = "collect_gate_exemption_rerun_unproven_terminal"
COLLECT_GATE_EXEMPTION_RERUN_STATE_KEY = "collect_gate_exemption_reruns"
COLLECT_GATE_EXEMPTION_RERUN_DEFERRED_STATE_KEY = "collect_gate_exemption_rerun_deferred"

# Actions run-listing eventual consistency is normally seconds, not tens of
# minutes. Past this horizon an unproven terminal state no longer justifies
# hiding a failed required check from the ordinary CI path.
UNPROVEN_TERMINAL_GRACE = timedelta(minutes=30)
UNPROVEN_TERMINAL_REPORTED_AT = "unproven_terminal_reported_at"


@dataclass(frozen=True)
class CollectGateExemptionRerunPlan:
    """How the stale exempted gate should shape this review pass."""

    suppress_check: bool = False
    triggered: bool = False
    in_progress: bool = False
    run_id: int | None = None
    label_applied_at: str | None = None
    checks: list[dict[str, Any]] | None = None
    janitor_config: OrchestratorConfig | None = None


def _stamp_key(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def latest_label_application(events: list[dict[str, Any]], label: str) -> datetime | None:
    """Latest ``labeled`` timeline event for *label*, or None when absent/unparseable."""
    matches: list[datetime] = []
    for event in events:
        if not isinstance(event, dict) or event.get("event") != "labeled":
            continue
        event_label = event.get("label")
        if not isinstance(event_label, dict) or event_label.get("name") != label:
            continue
        created = parse_iso_timestamp(event.get("created_at"))
        if created is not None:
            matches.append(created)
    return max(matches) if matches else None


def _failed_gate_run_id(checks: list[dict[str, Any]], required: tuple[str, ...]) -> int | None:
    summary = summarize_checks(checks, required)
    if COLLECT_ONLY_GATE_CHECK_NAME not in summary.failed:
        return None
    run_ids: set[int] = set()
    for check in checks:
        if str(check.get("name") or "") != COLLECT_ONLY_GATE_CHECK_NAME:
            continue
        run_id = check.get("runId")
        if not isinstance(run_id, int):
            run_id = _run_id_from_link(check.get("link"))
        if isinstance(run_id, int):
            run_ids.add(run_id)
    return min(run_ids) if run_ids else None


def _run_by_id(runs: list[dict[str, Any]] | None, run_id: int) -> dict[str, Any] | None:
    if runs is None:
        return None
    for run in runs:
        if not isinstance(run, dict):
            continue
        try:
            if int(run.get("id")) == run_id:
                return run
        except (TypeError, ValueError):
            continue
    return None


def _run_is_terminal(run: dict[str, Any]) -> bool:
    return str(run.get("status") or "").lower() == "completed"


def _label_entry(
    pr_state: dict[str, Any], state_key: str, head_sha: str, label_key: str
) -> dict[str, Any] | None:
    entries = pr_state.get(state_key)
    if not isinstance(entries, dict):
        return None
    head_entries = entries.get(head_sha)
    if not isinstance(head_entries, dict):
        return None
    entry = head_entries.get(label_key)
    return dict(entry) if isinstance(entry, dict) else None


def _deferred_removal_patch(
    pr_state: dict[str, Any], head_sha: str, label_key: str
) -> dict[str, Any]:
    """PR-state fragment removing one deferred marker, empty when nothing changed."""
    raw_entries = pr_state.get(COLLECT_GATE_EXEMPTION_RERUN_DEFERRED_STATE_KEY)
    if not isinstance(raw_entries, dict):
        return {}
    raw_head = raw_entries.get(head_sha)
    if not isinstance(raw_head, dict) or label_key not in raw_head:
        return {}
    entries = dict(raw_entries)
    head_entries = dict(raw_head)
    head_entries.pop(label_key, None)
    if head_entries:
        entries[head_sha] = head_entries
    else:
        entries.pop(head_sha, None)
    return {COLLECT_GATE_EXEMPTION_RERUN_DEFERRED_STATE_KEY: entries}


def _record_requested(
    *,
    state_file: Path,
    write_gate: WriteGate,
    pr_number: int,
    issue_number: int | None,
    head_sha: str,
    run_id: int,
    label: str,
    label_key: str,
    requested_at: datetime,
) -> None:
    """Persist the one-shot marker, the flake-debounce marker, and the audit event."""
    with state_lock(state_file):
        state = load_state(state_file)
        existing = state["prs"].get(str(pr_number), {})

        existing_reruns = existing.get(COLLECT_GATE_EXEMPTION_RERUN_STATE_KEY) or {}
        reruns = dict(existing_reruns) if isinstance(existing_reruns, dict) else {}
        existing_head_reruns = reruns.get(head_sha) or {}
        head_reruns = dict(existing_head_reruns) if isinstance(existing_head_reruns, dict) else {}
        head_reruns[label_key] = {
            "run_id": run_id,
            "requested_at": format_utc(requested_at),
        }
        reruns[head_sha] = head_reruns

        existing_attempts = existing.get("check_rerun_attempts") or {}
        existing_head = (
            existing_attempts.get(head_sha) if isinstance(existing_attempts, dict) else None
        )
        current_head = dict(existing_head) if isinstance(existing_head, dict) else {}
        prior_ids: set[int] = set()
        for raw_id in current_head.get(COLLECT_ONLY_GATE_CHECK_NAME) or []:
            try:
                prior_ids.add(int(raw_id))
            except (TypeError, ValueError):
                continue
        current_head[COLLECT_ONLY_GATE_CHECK_NAME] = sorted(prior_ids | {run_id})

        pr_update = {
            **existing,
            "number": pr_number,
            "issue_number": issue_number,
            COLLECT_GATE_EXEMPTION_RERUN_STATE_KEY: reruns,
            "check_rerun_attempts": {head_sha: current_head},
        }
        pr_update.update(_deferred_removal_patch(existing, head_sha, label_key))
        state["prs"][str(pr_number)] = pr_update
        state = write_gate.append_event(
            state,
            COLLECT_GATE_EXEMPTION_RERUN_TRIGGERED,
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "run_id": run_id,
                "head_sha": head_sha,
                "label": label,
                "label_applied_at": label_key,
                "check_name": COLLECT_ONLY_GATE_CHECK_NAME,
            },
        )
        write_gate.save_state(state)


def _record_failure(
    *,
    state_file: Path,
    write_gate: WriteGate,
    pr_number: int,
    issue_number: int | None,
    head_sha: str,
    label_key: str,
    run_id: int,
    error: str,
    clear_deferred: bool,
) -> None:
    with state_lock(state_file):
        state = load_state(state_file)
        if clear_deferred:
            existing = state["prs"].get(str(pr_number), {})
            removal = _deferred_removal_patch(existing, head_sha, label_key)
            if removal:
                state["prs"][str(pr_number)] = {
                    **existing,
                    "number": pr_number,
                    "issue_number": issue_number,
                    **removal,
                }
        state = write_gate.append_event(
            state,
            # event-consumer: audit-only -- the ordinary CI failure remains the actionable path;
            # this records why the exemption re-run itself was not started
            COLLECT_GATE_EXEMPTION_RERUN_FAILED,
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "run_id": run_id,
                "head_sha": head_sha,
                "error": error,
            },
        )
        write_gate.save_state(state)


def _record_deferred(
    *,
    state_file: Path,
    write_gate: WriteGate,
    pr_number: int,
    issue_number: int | None,
    head_sha: str,
    label_key: str,
    run_id: int,
    stale_started_at: datetime,
    now: datetime,
) -> None:
    """Persist an already-running refusal without consuming the one-shot marker."""
    with state_lock(state_file):
        state = load_state(state_file)
        existing = state["prs"].get(str(pr_number), {})
        raw_entries = existing.get(COLLECT_GATE_EXEMPTION_RERUN_DEFERRED_STATE_KEY) or {}
        entries = dict(raw_entries) if isinstance(raw_entries, dict) else {}
        raw_head = entries.get(head_sha) or {}
        head_entries = dict(raw_head) if isinstance(raw_head, dict) else {}
        prior = head_entries.get(label_key)
        prior_deferred_at = prior.get("deferred_at") if isinstance(prior, dict) else None
        prior_reported_at = (
            prior.get(UNPROVEN_TERMINAL_REPORTED_AT) if isinstance(prior, dict) else None
        )
        entry = {
            "run_id": run_id,
            "deferred_at": (
                prior_deferred_at if isinstance(prior_deferred_at, str) else format_utc(now)
            ),
            "stale_run_started_at": format_utc(stale_started_at),
        }
        if isinstance(prior_reported_at, str):
            entry[UNPROVEN_TERMINAL_REPORTED_AT] = prior_reported_at
        head_entries[label_key] = entry
        entries[head_sha] = head_entries
        state["prs"][str(pr_number)] = {
            **existing,
            "number": pr_number,
            "issue_number": issue_number,
            COLLECT_GATE_EXEMPTION_RERUN_DEFERRED_STATE_KEY: entries,
        }
        write_gate.save_state(state)


def _clear_deferred(
    *,
    state_file: Path,
    write_gate: WriteGate,
    pr_number: int,
    issue_number: int | None,
    head_sha: str,
    label_key: str,
) -> None:
    """Drop a refusal deferral whose containing attempt is now fresh evidence."""
    with state_lock(state_file):
        state = load_state(state_file)
        existing = state["prs"].get(str(pr_number), {})
        removal = _deferred_removal_patch(existing, head_sha, label_key)
        if not removal:
            return
        state["prs"][str(pr_number)] = {
            **existing,
            "number": pr_number,
            "issue_number": issue_number,
            **removal,
        }
        write_gate.save_state(state)


def _record_unproven_terminal(
    *,
    state_file: Path,
    write_gate: WriteGate,
    pr_number: int,
    issue_number: int | None,
    head_sha: str,
    label_key: str,
    state_key: str,
    proof_gap: str,
    waiting_since: str | None,
    now: datetime,
) -> None:
    """Emit the bounded-suppression alarm once for one head/label marker."""
    with state_lock(state_file):
        state = load_state(state_file)
        existing = state["prs"].get(str(pr_number), {})
        raw_entries = existing.get(state_key)
        if not isinstance(raw_entries, dict):
            return
        raw_head = raw_entries.get(head_sha)
        if not isinstance(raw_head, dict):
            return
        raw_marker = raw_head.get(label_key)
        if not isinstance(raw_marker, dict):
            return
        if raw_marker.get(UNPROVEN_TERMINAL_REPORTED_AT):
            return

        entries = dict(raw_entries)
        head_entries = dict(raw_head)
        marker = dict(raw_marker)
        marker[UNPROVEN_TERMINAL_REPORTED_AT] = format_utc(now)
        head_entries[label_key] = marker
        entries[head_sha] = head_entries
        state["prs"][str(pr_number)] = {
            **existing,
            "number": pr_number,
            "issue_number": issue_number,
            state_key: entries,
        }
        state = write_gate.append_event(
            state,
            # event-consumer: scripts/heartbeat_event_alarms.py::check_warning_events --
            # unbucketed warning-level rows are the operator-facing anomaly surface
            COLLECT_GATE_EXEMPTION_RERUN_UNPROVEN_TERMINAL,
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "run_id": marker.get("run_id"),
                "head_sha": head_sha,
                "label_applied_at": label_key,
                "proof_gap": proof_gap,
                "waiting_since": waiting_since,
                "bound_minutes": int(UNPROVEN_TERMINAL_GRACE.total_seconds() // 60),
            },
        )
        write_gate.save_state(state)


def _suppressing_config(
    config: OrchestratorConfig, checks: list[dict[str, Any]]
) -> tuple[OrchestratorConfig, list[dict[str, Any]]]:
    """The janitor input with the stale gate check and requirement removed."""
    auto_merge = replace(
        config.auto_merge,
        required_checks=tuple(
            name
            for name in config.auto_merge.required_checks
            if name != COLLECT_ONLY_GATE_CHECK_NAME
        ),
    )
    filtered = [
        check for check in checks if str(check.get("name") or "") != COLLECT_ONLY_GATE_CHECK_NAME
    ]
    return replace(config, auto_merge=auto_merge), filtered


def _suppressed_plan(
    *,
    config: OrchestratorConfig,
    checks: list[dict[str, Any]],
    run_id: int,
    label_key: str,
    triggered: bool = False,
) -> CollectGateExemptionRerunPlan:
    janitor_config, filtered = _suppressing_config(config, checks)
    return CollectGateExemptionRerunPlan(
        suppress_check=True,
        triggered=triggered,
        in_progress=not triggered,
        run_id=run_id,
        label_applied_at=label_key,
        checks=filtered,
        janitor_config=janitor_config,
    )


def _unproven_terminal_plan(
    *,
    config: OrchestratorConfig,
    checks: list[dict[str, Any]],
    state_file: Path,
    write_gate: WriteGate,
    pr_number: int,
    issue_number: int | None,
    head_sha: str,
    run_id: int,
    label_key: str,
    marker: dict[str, Any],
    state_key: str,
    bound_field: str,
    proof_gap: str,
    now: datetime,
) -> CollectGateExemptionRerunPlan:
    raw_since = marker.get(bound_field)
    since = parse_iso_timestamp(raw_since)
    if since is not None and now - since < UNPROVEN_TERMINAL_GRACE:
        return _suppressed_plan(
            config=config,
            checks=checks,
            run_id=run_id,
            label_key=label_key,
        )
    _record_unproven_terminal(
        state_file=state_file,
        write_gate=write_gate,
        pr_number=pr_number,
        issue_number=issue_number,
        head_sha=head_sha,
        label_key=label_key,
        state_key=state_key,
        proof_gap=proof_gap,
        waiting_since=raw_since if isinstance(raw_since, str) else None,
        now=now,
    )
    return CollectGateExemptionRerunPlan()


def _attempt_rerun(
    *,
    config: OrchestratorConfig,
    checks: list[dict[str, Any]],
    state_file: Path,
    write_gate: WriteGate,
    gh: GitHubLike,
    pr_number: int,
    issue_number: int | None,
    head_sha: str,
    run_id: int,
    label: str,
    label_key: str,
    stale_started_at: datetime,
    now: datetime,
) -> CollectGateExemptionRerunPlan:
    result = gh.workflow_run_command(run_id, "rerun_failed")
    if not result.ok:
        error = result.error or f"gh run rerun {run_id} exited {result.returncode}"
        already_running = is_rerun_already_running(error)
        _record_failure(
            state_file=state_file,
            write_gate=write_gate,
            pr_number=pr_number,
            issue_number=issue_number,
            head_sha=head_sha,
            label_key=label_key,
            run_id=run_id,
            error=error,
            clear_deferred=not already_running,
        )
        if already_running:
            _record_deferred(
                state_file=state_file,
                write_gate=write_gate,
                pr_number=pr_number,
                issue_number=issue_number,
                head_sha=head_sha,
                label_key=label_key,
                run_id=run_id,
                stale_started_at=stale_started_at,
                now=now,
            )
            return _suppressed_plan(
                config=config,
                checks=checks,
                run_id=run_id,
                label_key=label_key,
            )
        return CollectGateExemptionRerunPlan()

    _record_requested(
        state_file=state_file,
        write_gate=write_gate,
        pr_number=pr_number,
        issue_number=issue_number,
        head_sha=head_sha,
        run_id=run_id,
        label=label,
        label_key=label_key,
        requested_at=now,
    )
    return _suppressed_plan(
        config=config,
        checks=checks,
        run_id=run_id,
        label_key=label_key,
        triggered=True,
    )


def prepare_collect_gate_exemption_rerun(
    *,
    config: OrchestratorConfig,
    state_file: Path,
    write_gate: WriteGate,
    gh: GitHubLike,
    pr: dict[str, Any],
    pr_number: int,
    issue_number: int | None,
    checks: list[dict[str, Any]] | None,
    pr_state: dict[str, Any] | None,
    now: datetime,
) -> CollectGateExemptionRerunPlan:
    """Classify and, when needed, act on a stale exempted Collect-only gate.

    Every fail-closed proof gap (no current label, no timeline event, no
    workflow-run start time, or a run that started after the label) returns the
    inactive plan, so the pre-existing flake/rework path is byte-for-byte in
    charge. A requested re-run is marked both in this feature's one-shot ledger
    and in ``check_rerun_attempts`` so the older flake debounce cannot spend a
    second rerun once the exemption re-run comes back red. An already-running
    refusal instead occupies a separate deferral ledger: it waits for the
    containing run to turn terminal, accepts a terminal post-label attempt as
    fresh evidence, and spends the same one-shot rerun only when the terminal
    attempt is still the stale pre-label one. When the containing run cannot be
    proven terminal, suppression is bounded by ``UNPROVEN_TERMINAL_GRACE``;
    beyond it the pass falls through as ordinary CI and emits one warning event.
    """
    if checks is None or COLLECT_ONLY_GATE_CHECK_NAME not in config.auto_merge.required_checks:
        return CollectGateExemptionRerunPlan()
    run_id = _failed_gate_run_id(checks, config.auto_merge.required_checks)
    if run_id is None:
        return CollectGateExemptionRerunPlan()
    label = config.labels.collect_gate_exempt
    if label not in label_names(pr):
        return CollectGateExemptionRerunPlan()
    head_sha = str(pr.get("headRefOid") or "")
    if not head_sha:
        return CollectGateExemptionRerunPlan()

    events = gh.issue_timeline_events(pr_number)
    if events is None:
        return CollectGateExemptionRerunPlan()
    applied = latest_label_application(events, label)
    if applied is None:
        return CollectGateExemptionRerunPlan()
    label_key = _stamp_key(applied)

    runs = gh.workflow_runs_for_head(head_sha)
    run = _run_by_id(runs, run_id)
    proof_gap = "probe_failure" if runs is None else "run_missing"
    state = pr_state or {}

    requested = _label_entry(state, COLLECT_GATE_EXEMPTION_RERUN_STATE_KEY, head_sha, label_key)
    if requested is not None:
        # The check rollup commonly still shows the old failed job while the
        # re-run is underway. Keep the gate out of this pass only while the run
        # is either observably non-terminal or inside the bounded unproven
        # grace window; a terminal red re-run then falls through as ordinary CI.
        if run is not None:
            if _run_is_terminal(run):
                return CollectGateExemptionRerunPlan()
            return _suppressed_plan(
                config=config,
                checks=checks,
                run_id=run_id,
                label_key=label_key,
            )
        return _unproven_terminal_plan(
            config=config,
            checks=checks,
            state_file=state_file,
            write_gate=write_gate,
            pr_number=pr_number,
            issue_number=issue_number,
            head_sha=head_sha,
            run_id=run_id,
            label_key=label_key,
            marker=requested,
            state_key=COLLECT_GATE_EXEMPTION_RERUN_STATE_KEY,
            bound_field="requested_at",
            proof_gap=proof_gap,
            now=now,
        )

    deferred = _label_entry(
        state, COLLECT_GATE_EXEMPTION_RERUN_DEFERRED_STATE_KEY, head_sha, label_key
    )
    if deferred is not None:
        if run is not None and not _run_is_terminal(run):
            return _suppressed_plan(
                config=config,
                checks=checks,
                run_id=run_id,
                label_key=label_key,
            )
        if run is None:
            return _unproven_terminal_plan(
                config=config,
                checks=checks,
                state_file=state_file,
                write_gate=write_gate,
                pr_number=pr_number,
                issue_number=issue_number,
                head_sha=head_sha,
                run_id=run_id,
                label_key=label_key,
                marker=deferred,
                state_key=COLLECT_GATE_EXEMPTION_RERUN_DEFERRED_STATE_KEY,
                bound_field="deferred_at",
                proof_gap=proof_gap,
                now=now,
            )
        current_started_at = parse_iso_timestamp(run.get("run_started_at"))
        if current_started_at is not None and current_started_at >= applied:
            _clear_deferred(
                state_file=state_file,
                write_gate=write_gate,
                pr_number=pr_number,
                issue_number=issue_number,
                head_sha=head_sha,
                label_key=label_key,
            )
            return CollectGateExemptionRerunPlan()
        stale_started_at = parse_iso_timestamp(deferred.get("stale_run_started_at"))
        if stale_started_at is None or stale_started_at >= applied:
            return CollectGateExemptionRerunPlan()
        return _attempt_rerun(
            config=config,
            checks=checks,
            state_file=state_file,
            write_gate=write_gate,
            gh=gh,
            pr_number=pr_number,
            issue_number=issue_number,
            head_sha=head_sha,
            run_id=run_id,
            label=label,
            label_key=label_key,
            stale_started_at=stale_started_at,
            now=now,
        )

    if run is None:
        return CollectGateExemptionRerunPlan()
    started = parse_iso_timestamp(run.get("run_started_at"))
    if started is None or started >= applied:
        return CollectGateExemptionRerunPlan()

    return _attempt_rerun(
        config=config,
        checks=checks,
        state_file=state_file,
        write_gate=write_gate,
        gh=gh,
        pr_number=pr_number,
        issue_number=issue_number,
        head_sha=head_sha,
        run_id=run_id,
        label=label,
        label_key=label_key,
        stale_started_at=started,
        now=now,
    )
