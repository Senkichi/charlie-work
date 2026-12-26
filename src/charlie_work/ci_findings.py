from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from .checks import (
    _CheckClassification,
    _classify_check_run,
    _is_failing_run,
    summarize_checks,
)
from .collect_only_gate import COLLECT_ONLY_GATE_CHECK_NAME, parse_exemption_log_marker
from .config import DispatchConfig
from .dispatch_cadence import _dependency_root_blocker_progress
from .github import _job_id_from_link, label_names
from .state import is_dispatch_stale_alert_due, last_non_empty_dispatch


def _ci_status_section(
    checks: list[dict[str, Any]] | None,
    required: tuple[str, ...],
    checks_json_path: Path,
) -> str:
    if checks is None:
        return (
            "CI status could not be fetched by the orchestrator (`gh` failure). "
            f"Do not assume checks are green — inspect `{checks_json_path}` "
            "directly if CI status matters to this review.\n"
        )

    if not required:
        return (
            "No required checks are configured for this repo, so CI status was "
            "not deterministically verified before dispatch. Inspect "
            f"`{checks_json_path}` if CI status is relevant to your review.\n"
        )

    summary = summarize_checks(checks, required)
    lines: list[str] = []
    if summary.passed:
        lines.append(
            f"Required check(s) passing — verified deterministically by the "
            f"orchestrator before dispatch: {', '.join(summary.passed)}. Do "
            "not spend turns re-inspecting these."
        )
    if summary.pending:
        lines.append(
            f"Required check(s) still pending, not yet confirmed: {', '.join(summary.pending)}."
        )
    lines.append(f"`checks.json` is available at `{checks_json_path}` if a specific doubt arises.")

    non_required_failing, non_required_cancelled = _non_required_check_findings(checks, required)
    if non_required_failing:
        lines.append(
            "Non-required/informational check(s) currently failing (the "
            "janitor gate does not block on these — weigh them yourself): "
            + ", ".join(non_required_failing)
        )
    if non_required_cancelled:
        lines.append(
            "Non-required/informational check(s) cancelled (often infra-transient, "
            "not necessarily a code failure — weigh them yourself): "
            + ", ".join(non_required_cancelled)
        )

    return "\n".join(lines) + "\n"


def _non_required_check_findings(
    checks: list[dict[str, Any]], required: tuple[str, ...]
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    required_set = set(required)
    by_name: dict[str, list[dict[str, Any]]] = {}
    for check in checks:
        name = str(check.get("name") or "")
        if not name or name in required_set:
            continue
        by_name.setdefault(name, []).append(check)

    failing: list[str] = []
    cancelled: list[str] = []
    for name, runs in by_name.items():
        name_failed = False
        name_cancelled = False
        for check in runs:
            classification = _classify_check_run(check)
            if classification in {
                _CheckClassification.PASS,
                _CheckClassification.PENDING,
                _CheckClassification.EMPTY,
                _CheckClassification.SKIPPED,
            }:
                continue
            if classification == _CheckClassification.CANCELLED:
                name_cancelled = True
                continue
            name_failed = True
        if name_failed:
            failing.append(name)
        elif name_cancelled:
            cancelled.append(name)

    return tuple(sorted(failing)), tuple(sorted(cancelled))


def _backlog_is_non_empty(reachability: dict[str, Any]) -> bool:
    if not reachability.get("observed"):
        return False
    return reachability.get("open_total", 0) > 0


def _latest_non_empty_dispatch(state: dict[str, Any]) -> dict[str, Any] | None:
    return last_non_empty_dispatch(state)


def _parse_iso_ts(ts: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed


def check_dispatch_staleness(
    state: dict[str, Any],
    config: DispatchConfig,
    backlog_reachability: dict[str, Any],
    *,
    recent_issue_numbers: list[int] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "stale": False,
        "should_emit": False,
        "last_dispatch_at": None,
        "last_dispatch_issue_numbers": None,
        "age_seconds": None,
        "threshold_seconds": None,
        "backlog_observed": bool(backlog_reachability.get("observed", False)),
        "backlog_open_total": int(backlog_reachability.get("open_total", 0) or 0),
        "backlog_dispatchable": int(backlog_reachability.get("dispatchable", 0) or 0),
        "backlog_blocked_by_open_dependency": int(
            backlog_reachability.get("blocked_by_open_dependency", 0) or 0
        ),
        "reason": None,
    }

    threshold_minutes = config.dispatch_staleness_minutes
    if threshold_minutes <= 0:
        result["threshold_seconds"] = 0
        result["reason"] = "threshold_disabled"
        return result

    result["threshold_seconds"] = threshold_minutes * 60

    if now is None:
        now = datetime.now(UTC)

    if recent_issue_numbers:
        result["last_dispatch_at"] = now.replace(microsecond=0).isoformat().replace("+00:00", "Z")
        result["last_dispatch_issue_numbers"] = sorted(recent_issue_numbers)
        result["age_seconds"] = 0
        result["reason"] = "current_pass_dispatched"
        return result

    if not _backlog_is_non_empty(backlog_reachability):
        if not backlog_reachability.get("observed"):
            result["reason"] = "backlog_not_observed"
        else:
            result["reason"] = "empty_backlog"
        return result

    if config.host is not None and not config.default_host:
        if (
            result["backlog_dispatchable"] == 0
            and result["backlog_blocked_by_open_dependency"] == 0
        ):
            result["reason"] = "not_default_host"
            return result

    if result["backlog_dispatchable"] == 0 and result["backlog_blocked_by_open_dependency"] > 0:
        result["reason"] = "all_ready_blocked_by_dependencies"
        stall_minutes = config.dependency_stall_minutes
        roots = backlog_reachability.get("dependency_root_blockers")
        has_foreign_root = isinstance(roots, list) and any(
            isinstance(r, dict) and isinstance(r.get("number"), str) for r in roots
        )
        if stall_minutes > 0 and isinstance(roots, list) and roots and not has_foreign_root:
            stall_seconds = stall_minutes * 60
            details = _dependency_root_blocker_progress(state, roots, now)
            result["dependency_root_blockers"] = details
            if details and all(
                d["idle_seconds"] is None or d["idle_seconds"] > stall_seconds for d in details
            ):
                result["threshold_seconds"] = stall_seconds
                result["stale"] = True
                result["reason"] = "dependency_root_blocker_idle"
                result["age_seconds"] = max(
                    (d["idle_seconds"] for d in details if d["idle_seconds"] is not None),
                    default=None,
                )
                min_reminder_minutes = 240
                result["should_emit"] = is_dispatch_stale_alert_due(
                    state,
                    now=now,
                    reminder_minutes=max(stall_minutes, min_reminder_minutes),
                )
        return result

    latest = _latest_non_empty_dispatch(state)
    if latest is None:
        result["reason"] = "no_baseline"
        return result

    last_ts = _parse_iso_ts(latest["ts"])
    if last_ts is None:
        result["reason"] = "no_baseline"
        return result

    age_seconds = int((now - last_ts).total_seconds())
    result["last_dispatch_at"] = latest["ts"]
    result["last_dispatch_issue_numbers"] = list(latest["issue_numbers"])
    result["age_seconds"] = age_seconds

    if age_seconds > result["threshold_seconds"]:
        result["stale"] = True
        result["reason"] = "dispatch_stale"
        min_reminder_minutes = 240
        reminder_minutes = max(threshold_minutes, min_reminder_minutes)
        result["should_emit"] = is_dispatch_stale_alert_due(
            state, now=now, reminder_minutes=reminder_minutes
        )
    else:
        result["reason"] = "within_threshold"

    return result


def _annotation_to_required_change(check_name: str, annotation: dict[str, Any]) -> str | None:
    if not isinstance(annotation, dict):
        return None
    if str(annotation.get("annotation_level") or "").strip() != "failure":
        return None
    message = str(annotation.get("message") or "").strip()
    if not message:
        return None
    path = str(annotation.get("path") or "").strip()
    start_line = annotation.get("start_line")
    if path and isinstance(start_line, int):
        location = f"{path}:{start_line}"
    elif path:
        location = path
    else:
        location = None
    return f"{check_name}: {location} — {message}" if location else f"{check_name}: {message}"


def _required_changes_from_checks(
    checks: list[dict[str, Any]] | None,
    failed_required_checks: tuple[str, ...],
    fetch_annotations: Callable[[int], list[dict[str, Any]]],
) -> list[str]:
    if not checks or not failed_required_checks:
        return []
    failed_names = set(failed_required_checks)
    required_changes: list[str] = []
    for check in checks:
        name = str(check.get("name") or "")
        if name not in failed_names:
            continue
        if not _is_failing_run(check):
            continue
        check_run_id = check.get("databaseId")
        entries = (
            [
                entry
                for annotation in fetch_annotations(check_run_id)
                if (entry := _annotation_to_required_change(name, annotation)) is not None
            ]
            if isinstance(check_run_id, int)
            else []
        )
        required_changes.extend(entries)
        link = str(check.get("link") or "").strip()
        if not link:
            continue
        if entries:
            required_changes.append(f"{name}: failing run — {link}")
        else:
            required_changes.append(
                f"{name}: no per-line annotations available from GitHub; "
                f"inspect the failing run at {link}"
            )
    return required_changes


def _collect_gate_exemption_section(
    checks: list[dict[str, Any]] | None,
    pr: dict[str, Any],
    exemption_label: str,
    fetch_job_log: Callable[[int], str | None],
) -> str:
    label_present = exemption_label in label_names(pr)
    head_sha = str(pr.get("headRefOid") or "")

    gate_check = next(
        (
            check
            for check in (checks or [])
            if str(check.get("name") or "") == COLLECT_ONLY_GATE_CHECK_NAME
        ),
        None,
    )

    payload: dict[str, Any] | None = None
    evidence = "none"
    if gate_check is not None:
        job_id = gate_check.get("databaseId")
        if not isinstance(job_id, int) or isinstance(job_id, bool):
            job_id = _job_id_from_link(gate_check.get("link"))
        if job_id is None:
            evidence = "unavailable"
        else:
            log_text = fetch_job_log(job_id)
            if log_text is None:
                evidence = "unavailable"
            else:
                payload = parse_exemption_log_marker(log_text)
                if payload is not None:
                    recorded = payload.get("head_sha")
                    evidence = (
                        "verified"
                        if recorded and head_sha and str(recorded) == head_sha
                        else "stale"
                    )

    waived = payload.get("waived") if payload else None
    if not isinstance(waived, list):
        waived = []

    def _finding_line(finding: Any) -> str:
        if not isinstance(finding, dict):
            return f"- {finding}"
        line = f"- `{finding.get('kind')}`: `{finding.get('leaf_name')}`"
        source = finding.get("source_module")
        if source:
            line += f" (from `{source}`)"
        return line

    heading = "**Collect-gate exemption (issue #1686):** "

    if evidence == "verified" and payload is not None and payload.get("active"):
        if waived:
            label_state = (
                f"label `{exemption_label}` is applied to this PR"
                if label_present
                else f"label `{exemption_label}` is no longer applied (it was removed after this gate run)"
            )
            lines = [
                heading
                + f"{label_state}. The collect-only gate **waived "
                + f"{len(waived)} enforced finding(s)** on the reviewed head "
                + f"`{head_sha}`:"
            ]
            lines.extend(_finding_line(f) for f in waived)
            lines.append(
                "The gate ran the full comparison -- these findings were "
                "reported and then waived by the operator-applied label, not "
                "suppressed. An exemption does not make a deletion correct: "
                "weigh each waived finding against the diff yourself."
            )
            return "\n".join(lines) + "\n"
        label_state = (
            f"label `{exemption_label}` is applied to this PR"
            if label_present
            else f"label `{exemption_label}` is no longer applied (it was removed after this gate run)"
        )
        stale_note = "The label is stale and can be removed." if label_present else ""
        return (
            heading
            + f"{label_state}, and the gate reported no enforced findings on "
            + f"the reviewed head -- **nothing was waived**.{(' ' + stale_note) if stale_note else ''}\n"
        )

    if evidence == "verified" and payload is not None and not payload.get("active"):
        if label_present:
            return (
                heading
                + f"label `{exemption_label}` is applied to this PR NOW, but "
                + "the gate run on the reviewed head resolved it as absent "
                + f"({payload.get('detail')}) -- **no findings were waived**. "
                + "If the waiver was intended, an operator must rerun the "
                + "gate job so it re-reads the live labels.\n"
            )
        return ""

    if evidence == "stale":
        recorded = payload.get("head_sha") if payload else None
        label_state = (
            f"label `{exemption_label}` is applied to this PR, and " if label_present else ""
        )
        return (
            heading
            + label_state
            + "exemption evidence exists in the gate job's log but could not "
            + f"be verified against the reviewed head `{head_sha}` "
            + f"(recorded for `{recorded or 'an unknown head'}`) -- treating "
            + "it as stale evidence, NOT as a waiver for this head.\n"
        )

    if label_present:
        reason = (
            "the gate job's log could not be fetched"
            if evidence == "unavailable"
            else "the gate job's log carries no exemption record (the run may "
            "predate --pr support, or the job could not be located)"
        )
        return (
            heading
            + f"label `{exemption_label}` is applied to this PR, but no "
            + f"exemption evidence was found for the reviewed head -- {reason}. "
            + "Do NOT treat the label as proof of a waiver: verify the gate "
            + "job's output directly.\n"
        )

    return ""
