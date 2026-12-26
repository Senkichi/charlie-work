from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .attachment_contracts.archetypes import scan_tree
from .attachment_contracts.excludes import load_excludes
from .attachment_contracts.review_delta import (
    RatchetablePoint,
    compute_ratchetable,
    reconstruct_baseline_head_text,
)

if TYPE_CHECKING:
    from .config import InfraBlockedConfig


@dataclass(frozen=True)
class CheckSummary:
    required: tuple[str, ...]
    passed: tuple[str, ...]
    pending: tuple[str, ...]
    failed: tuple[str, ...]
    missing: tuple[str, ...]
    infra_failed: tuple[str, ...]
    infra_blocked: tuple[str, ...] = ()
    unavailable: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return (
            not self.pending
            and not self.failed
            and not self.missing
            and not self.infra_failed
            and not self.infra_blocked
            and not self.unavailable
        )


class _CheckClassification(Enum):
    PASS = "pass"
    PENDING = "pending"
    EMPTY = "empty"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    INFRA = "infra"
    INFRA_BLOCKED = "infra_blocked"
    FAIL = "fail"


def _classify_check_run(check: dict[str, Any]) -> _CheckClassification:
    state = str(check.get("state") or "").upper()
    bucket = str(check.get("bucket") or "").lower()

    if state == "SUCCESS" or bucket == "pass":
        return _CheckClassification.PASS
    if state in {"PENDING", "QUEUED", "IN_PROGRESS", "REQUESTED"} or bucket == "pending":
        return _CheckClassification.PENDING
    if not state and not bucket:
        return _CheckClassification.EMPTY
    if state in {"SKIPPED", "NEUTRAL"}:
        return _CheckClassification.SKIPPED
    if state == "CANCELLED":
        return _CheckClassification.CANCELLED
    if state == "INFRA_BLOCKED":
        return _CheckClassification.INFRA_BLOCKED
    if state in {"INFRA_FAILURE", "TIMED_OUT"}:
        return _CheckClassification.INFRA
    return _CheckClassification.FAIL


def summarize_checks(
    checks: list[dict[str, Any]] | None, required: tuple[str, ...]
) -> CheckSummary:
    if checks is None:
        return CheckSummary(
            required=required,
            passed=(),
            pending=(),
            failed=(),
            missing=(),
            infra_failed=(),
            infra_blocked=(),
            unavailable=required,
        )

    by_name: dict[str, list[dict[str, Any]]] = {}
    for check in checks:
        name = str(check.get("name") or "")
        if name not in by_name:
            by_name[name] = []
        by_name[name].append(check)

    passed: list[str] = []
    pending: list[str] = []
    failed: list[str] = []
    missing: list[str] = []
    infra_failed: list[str] = []
    infra_blocked: list[str] = []

    for name in required:
        runs = by_name.get(name)
        if not runs:
            missing.append(name)
            continue

        name_failed = False
        name_pending = False
        name_infra_failed = False
        name_infra_blocked = False

        for check in runs:
            classification = _classify_check_run(check)

            if classification == _CheckClassification.PASS:
                continue
            if classification in {_CheckClassification.PENDING, _CheckClassification.EMPTY}:
                name_pending = True
            elif classification == _CheckClassification.SKIPPED:
                continue
            elif classification == _CheckClassification.INFRA_BLOCKED:
                name_infra_blocked = True
            elif classification in {_CheckClassification.CANCELLED, _CheckClassification.INFRA}:
                name_infra_failed = True
            elif classification == _CheckClassification.FAIL:
                name_failed = True

        if name_failed:
            failed.append(name)
        elif name_infra_blocked:
            infra_blocked.append(name)
        elif name_infra_failed:
            infra_failed.append(name)
        elif name_pending:
            pending.append(name)
        else:
            passed.append(name)

    return CheckSummary(
        required=required,
        passed=tuple(passed),
        pending=tuple(pending),
        failed=tuple(failed),
        missing=tuple(missing),
        infra_failed=tuple(infra_failed),
        infra_blocked=tuple(infra_blocked),
        unavailable=(),
    )


_ACTIONS_RUN_LINK_RE = re.compile(r"/actions/runs/(\d+)/job/")


def _run_id_from_link(link: str | None) -> int | None:
    if not link:
        return None
    match = _ACTIONS_RUN_LINK_RE.search(link)
    if not match:
        return None
    return int(match.group(1))


@dataclass(frozen=True)
class CheckDebounceResult:
    rerun_run_ids: tuple[int, ...] = ()
    check_rerun_attempts: dict[str, Any] = field(default_factory=dict)
    definitive_failed: tuple[str, ...] = ()


def classify_check_failures(
    checks: list[dict[str, Any]] | None,
    required: tuple[str, ...],
    pr_state: dict[str, Any] | None,
    head_sha: str | None,
    *,
    record_attempts: bool = True,
) -> CheckDebounceResult:
    if not required:
        return CheckDebounceResult()

    summary = summarize_checks(checks, required)

    attempts_state: dict[str, Any] = dict((pr_state or {}).get("check_rerun_attempts") or {})
    current_attempts: dict[str, Any]
    if head_sha:
        current_attempts = dict(attempts_state.get(head_sha) or {})
    else:
        current_attempts = {}

    passing: set[str] = set(summary.passed)
    for name in list(current_attempts):
        if name in passing:
            del current_attempts[name]

    runs_by_name: dict[str, list[dict[str, Any]]] = {}
    if checks:
        for check in checks:
            name = str(check.get("name") or "")
            if name in required:
                runs_by_name.setdefault(name, []).append(check)

    rerun_run_ids: list[int] = []
    definitive_failed: list[str] = []

    for name in summary.failed:
        failed_run_ids: set[int] = set()
        for check in runs_by_name.get(name, []):
            if not _is_failing_run(check):
                continue
            run_id: int | None = check.get("runId")
            if not isinstance(run_id, int):
                run_id = _run_id_from_link(check.get("link"))
            if isinstance(run_id, int):
                failed_run_ids.add(run_id)

        if not failed_run_ids:
            definitive_failed.append(name)
            continue

        attempted_run_ids: set[int] = set(current_attempts.get(name, []))
        new_run_ids = failed_run_ids - attempted_run_ids

        if not new_run_ids:
            definitive_failed.append(name)
            continue

        if record_attempts:
            rerun_run_ids.extend(sorted(new_run_ids))
            current_attempts[name] = sorted(attempted_run_ids | new_run_ids)
        else:
            definitive_failed.append(name)

    if head_sha:
        attempts_state = {head_sha: current_attempts}
    else:
        attempts_state = {}

    return CheckDebounceResult(
        rerun_run_ids=tuple(sorted(set(rerun_run_ids))),
        check_rerun_attempts=attempts_state,
        definitive_failed=tuple(definitive_failed),
    )


def _is_failing_run(check: dict[str, Any]) -> bool:
    return _classify_check_run(check) == _CheckClassification.FAIL


def _is_infra_run(check: dict[str, Any]) -> bool:
    return _classify_check_run(check) in {
        _CheckClassification.CANCELLED,
        _CheckClassification.INFRA,
    }


_SETUP_STEP_NAMES: frozenset[str] = frozenset(
    {"set up job", "checkout", "initialize", "complete job"}
)


def _parse_actions_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _job_duration_seconds(job: dict[str, Any]) -> float | None:
    started = _parse_actions_ts(job.get("started_at"))
    completed = _parse_actions_ts(job.get("completed_at"))
    if started is None or completed is None:
        return None
    delta = (completed - started).total_seconds()
    if delta < 0:
        return None
    return delta


def is_infra_blocked_check(
    job: dict[str, Any],
    annotations: list[dict[str, Any]] | None,
    config: InfraBlockedConfig,
) -> bool:
    if not isinstance(job, dict):
        return False
    if not config.enabled:
        return False
    if str(job.get("conclusion") or "").upper() != "FAILURE":
        return False

    patterns = config.annotation_patterns
    if patterns:
        raw_annotations = annotations if isinstance(annotations, list) else []
        for annotation in raw_annotations:
            if not isinstance(annotation, dict):
                continue
            message = str(annotation.get("message") or "").lower()
            if any(pattern.lower() in message for pattern in patterns if pattern):
                return True

    steps = job.get("steps")
    if steps is None:
        return True
    if isinstance(steps, list):
        non_setup = [
            s
            for s in steps
            if isinstance(s, dict) and str(s.get("name") or "").lower() not in _SETUP_STEP_NAMES
        ]
        if len(steps) == 0 or len(non_setup) == 0:
            return True

    return False


@dataclass(frozen=True)
class InfraRerunResult:
    rerun_run_ids: tuple[int, ...] = ()
    infra_rerun_attempts: dict[str, Any] = field(default_factory=dict)
    definitive_failed: tuple[str, ...] = ()


def classify_infra_failures(
    checks: list[dict[str, Any]] | None,
    required: tuple[str, ...],
    pr_state: dict[str, Any] | None,
    head_sha: str | None,
    *,
    record_attempts: bool = True,
    attempt_cap: int = 2,
) -> InfraRerunResult:
    if not required:
        return InfraRerunResult()

    summary = summarize_checks(checks, required)

    attempts_state: dict[str, Any] = dict((pr_state or {}).get("infra_rerun_attempts") or {})
    current_attempts: dict[str, Any]
    if head_sha:
        current_attempts = dict(attempts_state.get(head_sha) or {})
    else:
        current_attempts = {}

    passing: set[str] = set(summary.passed)
    for name in list(current_attempts):
        if name in passing:
            del current_attempts[name]

    runs_by_name: dict[str, list[dict[str, Any]]] = {}
    if checks:
        for check in checks:
            name = str(check.get("name") or "")
            if name in required:
                runs_by_name.setdefault(name, []).append(check)

    rerun_run_ids: list[int] = []
    definitive_failed: list[str] = []

    for name in summary.infra_failed:
        infra_run_ids: set[int] = set()
        for check in runs_by_name.get(name, []):
            if not _is_infra_run(check):
                continue
            run_id: int | None = check.get("runId")
            if not isinstance(run_id, int):
                run_id = _run_id_from_link(check.get("link"))
            if isinstance(run_id, int):
                infra_run_ids.add(run_id)

        if not infra_run_ids:
            definitive_failed.append(name)
            continue

        if not record_attempts:
            definitive_failed.append(name)
            continue

        name_attempts: dict[str, int] = dict(current_attempts.get(name) or {})
        eligible_run_ids = {
            run_id for run_id in infra_run_ids if name_attempts.get(str(run_id), 0) < attempt_cap
        }

        if not eligible_run_ids:
            definitive_failed.append(name)
            continue

        rerun_run_ids.extend(sorted(eligible_run_ids))
        for run_id in eligible_run_ids:
            name_attempts[str(run_id)] = name_attempts.get(str(run_id), 0) + 1
        current_attempts[name] = name_attempts

    if head_sha:
        attempts_state = {head_sha: current_attempts}
    else:
        attempts_state = {}

    return InfraRerunResult(
        rerun_run_ids=tuple(sorted(set(rerun_run_ids))),
        infra_rerun_attempts=attempts_state,
        definitive_failed=tuple(definitive_failed),
    )


def workflow_run_terminal_by_id(
    runs: list[dict[str, Any]] | None,
) -> dict[int, bool] | None:
    if runs is None:
        return None
    out: dict[int, bool] = {}
    for run in runs:
        if not isinstance(run, dict):
            continue
        try:
            run_id = int(run.get("id"))
        except (TypeError, ValueError):
            continue
        out[run_id] = str(run.get("status") or "").lower() == "completed"
    return out


def compute_ratchetable_points(
    repo_root: Path,
    diff: str,
    head_document: dict[str, object] | None,
    hosts_baselined: set[str],
    changed_files: frozenset[str],
) -> tuple[RatchetablePoint, ...]:
    try:
        if head_document is None:
            return ()
        from .janitor import iter_diff_files

        content_overrides: dict[str, str] = {}
        diff_hunks_by_name = {
            name: (is_new, hunks) for name, is_new, hunks in iter_diff_files(diff)
        }
        for host_file in hosts_baselined:
            entry = diff_hunks_by_name.get(host_file)
            if entry is None:
                continue
            is_new, hunks = entry
            if is_new:
                base_content: str | None = None
            else:
                try:
                    base_content = (repo_root / host_file).read_text(encoding="utf-8")
                except OSError:
                    continue
            head_content = reconstruct_baseline_head_text(base_content, "\n".join(hunks))
            if head_content is not None:
                content_overrides[host_file] = head_content
        if not content_overrides:
            return ()
        excludes = load_excludes(repo_root)
        scan = scan_tree(repo_root, excludes, content_overrides=content_overrides)
        return compute_ratchetable(scan.points, head_document, changed_files)
    except Exception:
        return ()
