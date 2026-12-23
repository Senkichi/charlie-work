from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from . import host as _host, host_routing, reconcile_salvage, reconcile_worker_sweep, worker_fate
from .config import (
    DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS,
    OrchestratorConfig,
)
from .escalation import (
    _escalate_issue,
    _escalation_edge,
    _escalation_label,
    _repair_reason_class,
)
from .github import (
    GitHubError,
    GitHubLike,
    GraphQLBudgetError,
    _LIST_LIMIT,  # noqa: F401 (re-export: tests import it from here)
    build_branch_issue_validator_from_issues,
    label_names,
)
from .issue_linking import fleet_owns_pr, linked_issue_number
from .instrumentation import query_events
from .labels import TransitionOutcome, apply_issue_labels, transition
from .local_lane import synthesize_open_pr
from .local_work_park import publishes_pull_requests
from .merge_finalize import _merged_issue_fields
from .merge_path.gather import persisted_from
from .merge_path.model import MERGEQUEUE_DWELL_FIELDS, MERGEQUEUE_WEDGED_REVOKE
from .paths import resolved_layout, runtime_paths
from .queue_bot import is_queue_bot_pr  # noqa: F401 (deliberate re-export)
from .review_decision import review_decision as _resolve_review_decision
from .state import (
    DELIBERATELY_UNCLASSIFIED_ESCALATION_EVENT_KINDS,
    ESCALATION_REASON_CLASS_BY_EVENT_KIND,
    ESCALATION_REASON_CLASSES,
    ORCHESTRATOR_OWNED_ISSUE_STATUSES,
    PASSIVE_OPEN_STATUS,
    SINK_STATUSES,
    append_event,
    is_claim_stale,
    load_state_locked,
    set_throttled_until,
    utc_now,
    without_review_dispatch_claim,
)
from .worktree import (
    remove_review_checkout,
    review_checkout_kwargs,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DriftItem:
    kind: str
    issue_number: int | None
    pr_number: int | None
    detail: str
    fix_actions: tuple[str, ...]
    remove_labels: tuple[str, ...] = ()
    add_labels: tuple[str, ...] = ()
    branch: str | None = None
    base_branch: str | None = None
    new_status: str | None = None
    throttle_reason: str | None = None
    throttle_adapter_kind: str | None = None
    throttle_harness: str | None = None
    throttle_model: str | None = None
    reason: str | None = None
    failure_kind: str | None = None
    mergequeue_revoked_reason: str | None = None


ACTIVE_STATE_STATUSES: frozenset[str] = frozenset(
    {
        "dispatched",
        "dispatch_pending",
        "manifest_written",
        "dispatch_failed",
        "rework_requested",
        "reviewing",
        "open_passive",
        "escalated",
    }
)

DORMANT_CONVERGENCE_EXCLUDED_STATUSES: frozenset[str] = frozenset({"escalated"})

_LABEL_STALE_STATUSES: frozenset[str] = frozenset(
    {
        "dispatch_failed",
        "open_passive",
    }
)
_LABEL_CORROBORATING_STATUSES: frozenset[str] = ACTIVE_STATE_STATUSES - _LABEL_STALE_STATUSES


def _issue_state(issue: dict[str, Any] | None) -> str:
    if issue is None:
        return ""
    return str(issue.get("state") or "OPEN").upper()


def _normalize_reconcile_pr(pr: dict[str, Any]) -> dict[str, Any]:
    if isinstance(pr.get("head"), dict) and pr.get("headRefName") is None:
        head = pr.get("head") or {}
        base = pr.get("base") or {}
        head_repo = (head.get("repo") or {}).get("full_name")
        base_repo = (base.get("repo") or {}).get("full_name")
        is_cross_repository = (
            None if head_repo is None or base_repo is None else head_repo != base_repo
        )

        raw_state = str(pr.get("state") or "open").lower()
        if pr.get("merged") or pr.get("merged_at"):
            state = "MERGED"
        elif raw_state == "closed":
            state = "CLOSED"
        else:
            state = "OPEN"

        raw_user = pr.get("user")
        author = {"login": raw_user.get("login")} if isinstance(raw_user, dict) else None
        return {
            "number": pr.get("number"),
            "title": pr.get("title"),
            "url": pr.get("html_url") or pr.get("url"),
            "headRefName": head.get("ref"),
            "baseRefName": base.get("ref"),
            "body": pr.get("body"),
            "state": state,
            "labels": pr.get("labels", []),
            "author": author,
            "isDraft": bool(pr.get("draft")),
            "isCrossRepository": is_cross_repository,
            "headRefOid": head.get("sha"),
            "closedAt": pr.get("closed_at"),
        }

    return pr


def _fetch_prs(gh: GitHubLike) -> list[dict[str, Any]]:
    if not publishes_pull_requests(gh):
        return []
    per_page = 100
    all_prs: list[dict[str, Any]] = []
    page = 1
    while True:
        result = gh.run(
            [
                "api",
                f"repos/{{owner}}/{{repo}}/pulls?state=all&per_page={per_page}&page={page}",
            ],
            json_output=True,
        )
        if not isinstance(result, list):
            raise GitHubError(
                f"reconcile: `gh api pulls?state=all` returned {type(result).__name__}, not a list; "
                f"refusing to treat an unreadable PR snapshot as an empty one "
                "(that reading would drop every tracked PR from state.json)"
            )
        if not result:
            break
        all_prs.extend(_normalize_reconcile_pr(pr) for pr in result)
        if len(result) < per_page:
            break
        page += 1
    return all_prs


def _repo_slug(gh: GitHubLike) -> str:
    try:
        return gh.name_with_owner()
    except Exception:
        return "?"


def _normalize_reconcile_issue(issue: dict[str, Any]) -> dict[str, Any]:
    if isinstance(issue, dict) and "html_url" in issue:
        normalized = dict(issue)
        normalized["url"] = normalized.pop("html_url")
        return normalized
    return issue


def _fetch_issues(gh: GitHubLike) -> list[dict[str, Any]]:
    per_page = 100
    all_issues: list[dict[str, Any]] = []
    page = 1
    while True:
        result = gh.run(
            [
                "api",
                f"repos/{{owner}}/{{repo}}/issues?state=all&per_page={per_page}&page={page}",
            ],
            json_output=True,
        )
        if not isinstance(result, list):
            raise GitHubError(
                f"reconcile: `gh api issues?state=all` returned {type(result).__name__}, not a list; "
                f"refusing to treat an unreadable issue snapshot as an empty one "
                "(that reading would drop every tracked issue from state.json)"
            )
        if not result:
            break
        for issue in result:
            if not isinstance(issue, dict):
                continue
            if issue.get("pull_request"):
                continue
            all_issues.append(_normalize_reconcile_issue(issue))
        if len(result) < per_page:
            break
        page += 1
    return all_issues


def _fetch_issue_list(gh: GitHubLike) -> list[dict[str, Any]]:
    if publishes_pull_requests(gh):
        return _fetch_issues(gh)
    return gh.issue_list(state="all")


@dataclass(frozen=True)
class DriftSnapshot:
    prs: tuple[dict[str, Any], ...]
    issues: tuple[dict[str, Any], ...]
    now: datetime
    check_runs_by_head: Mapping[str, list[dict[str, Any]] | None] = field(default_factory=dict)


def gather_drift_snapshot(
    gh: GitHubLike,
    config: OrchestratorConfig,
    *,
    repo_root: Path | None = None,  # noqa: ARG001 -- the later Worker read uses it
    now: datetime | None = None,
) -> DriftSnapshot:
    round_now = now if now is not None else _host.current().clock.now()
    if publishes_pull_requests(gh):
        prs = _fetch_prs(gh)
    else:
        prs = []
    issues = _fetch_issue_list(gh)

    check_runs_by_head: dict[str, list[dict[str, Any]] | None] = {}
    for pr in prs:
        if is_queue_bot_pr(pr, config):
            continue
        if str(pr.get("state") or "").upper() != "OPEN":
            continue
        if "blocked" not in label_names(pr):
            continue
        if pr.get("number") is None:
            continue
        head_sha = pr.get("headRefOid")
        if not head_sha:
            continue
        head_sha = str(head_sha)
        if head_sha not in check_runs_by_head:
            check_runs_by_head[head_sha] = gh.commit_check_runs(head_sha)

    return DriftSnapshot(
        prs=tuple(prs),
        issues=tuple(issues),
        now=round_now,
        check_runs_by_head=MappingProxyType(check_runs_by_head),
    )


def _check_runs_for_head(
    gh: GitHubLike, snapshot: DriftSnapshot | None, head_sha: str
) -> list[dict[str, Any]] | None:
    if snapshot is not None and head_sha in snapshot.check_runs_by_head:
        return snapshot.check_runs_by_head[head_sha]
    return gh.commit_check_runs(head_sha)


def detect_all_drift(
    gh: GitHubLike,
    state: dict[str, Any],
    config: OrchestratorConfig,
    *,
    repo_root: Path | None = None,
    state_path: Path | None = None,
    now: datetime | None = None,
    host_effects: bool = True,
    skip_dead_session_sweep: bool = False,
) -> list[DriftItem]:
    snapshot = gather_drift_snapshot(gh, config, repo_root=repo_root, now=now)
    return (
        detect_drift(
            gh,
            state,
            config,
            repo_root=repo_root,
            skip_dead_session_sweep=skip_dead_session_sweep,
            host_effects=host_effects,
            state_path=state_path,
            now=snapshot.now,
            snapshot=snapshot,
        )
        + detect_aviator_stale_blocked(
            gh, config, repo_root=repo_root, state=state, snapshot=snapshot
        )
        + detect_mergequeue_not_approved(gh, config, repo_root=repo_root, snapshot=snapshot)
        + detect_mergequeue_wedged(
            gh, config, state, repo_root=repo_root, now=snapshot.now, snapshot=snapshot
        )
    )


AVIATOR_CHECK_NAME = "aviator/checks"
AVIATOR_BLOCKED_MESSAGE = "PR has a blocked label, remove to re-queue"


def _pr_review_approved_at_head(
    config: OrchestratorConfig, repo_root: Path | None, pr_number: int, head_sha: str
) -> bool:
    if repo_root is None:
        return False
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    resolved = _resolve_review_decision(paths.prs / f"pr-{pr_number}", None, head_sha)
    return resolved.decision == "approved" and not resolved.stale


def _mergequeue_requeue_capped(
    config: OrchestratorConfig,
    repo_root: Path | None,
    pr_number: int,
    head_sha: str,
    *,
    state: dict[str, Any] | None = None,
) -> bool:
    cap = config.auto_merge.mergequeue_requeue_cap
    if not (config.auto_merge.mergequeue_label and cap > 0 and head_sha and repo_root):
        return False
    try:
        if state is None:
            paths = runtime_paths(repo_root, config.runtime.state_dir)
            state = load_state_locked(paths.state_file)
        entry = state.get("prs", {}).get(str(pr_number), {})
        if not isinstance(entry, dict):
            return False
        persisted = persisted_from(entry)
        if persisted.mergequeue_requeues_head_sha != head_sha:
            return False
        return int(persisted.mergequeue_requeues or 0) >= cap
    except (OSError, TypeError, ValueError, KeyError):
        return False


def detect_aviator_stale_blocked(
    gh: GitHubLike,
    config: OrchestratorConfig,
    *,
    repo_root: Path | None = None,
    state: dict[str, Any] | None = None,
    snapshot: DriftSnapshot | None = None,
) -> list[DriftItem]:
    drift: list[DriftItem] = []
    pr_rows = snapshot.prs if snapshot is not None else _fetch_prs(gh)
    for pr in pr_rows:
        if is_queue_bot_pr(pr, config):
            continue
        if str(pr.get("state") or "").upper() != "OPEN":
            continue
        if "blocked" not in label_names(pr):
            continue
        pr_number = pr.get("number")
        head_sha = pr.get("headRefOid")
        if pr_number is None or not head_sha:
            continue
        pr_number = int(pr_number)

        check_runs = _check_runs_for_head(gh, snapshot, str(head_sha))
        if not check_runs:
            continue

        latest_by_name = _latest_check_runs_by_name(check_runs)

        aviator_run = latest_by_name.get(AVIATOR_CHECK_NAME)
        if aviator_run is None or aviator_run.get("conclusion") != "failure":
            continue
        summary = str((aviator_run.get("output") or {}).get("summary") or "")
        if AVIATOR_BLOCKED_MESSAGE not in summary:
            continue

        other_checks_green = all(
            run.get("conclusion") == "success"
            for name, run in latest_by_name.items()
            if name != AVIATOR_CHECK_NAME
        )
        if not other_checks_green:
            continue

        issue_number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=config.dispatch.branch_prefix,
        )
        mergequeue_label = config.auto_merge.mergequeue_label
        add_labels: tuple[str, ...] = ()
        if (
            mergequeue_label
            and mergequeue_label not in label_names(pr)
            and _pr_review_approved_at_head(config, repo_root, pr_number, str(head_sha))
            and not _mergequeue_requeue_capped(
                config, repo_root, pr_number, str(head_sha), state=state
            )
        ):
            add_labels = (mergequeue_label,)

        fix_actions = [f"remove label 'blocked' from PR #{pr_number}"]
        if add_labels:
            fix_actions.append(
                f"add label {mergequeue_label!r} to PR #{pr_number} (Aviator re-queue)"
            )
        drift.append(
            DriftItem(
                kind="aviator_stale_blocked",
                issue_number=issue_number,
                pr_number=pr_number,
                detail=(
                    f"PR #{pr_number} has a stale Aviator 'blocked' label -- all real CI "
                    "checks are green but aviator/checks still reports the blocked-label "
                    "failure"
                ),
                fix_actions=tuple(fix_actions),
                remove_labels=("blocked",),
                add_labels=add_labels,
            )
        )
    return drift


def _mergequeue_revocation_detail(
    config: OrchestratorConfig,
    repo_root: Path,
    pr_number: int,
    head_sha: str,
    mergequeue_label: str,
) -> tuple[str, str]:
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    resolved = _resolve_review_decision(paths.prs / f"pr-{pr_number}", None, head_sha)
    if resolved.missing:
        return (
            f"no readable review-decision.json for PR #{pr_number}",
            "not_approved",
        )
    verdict = resolved.decision
    if verdict != "approved":
        return (
            f"recorded decision is {verdict!r}, not 'approved'",
            "not_approved",
        )
    reviewed_head = resolved.reviewed_head_sha
    reviewed_head_display = str(reviewed_head)[:12] if reviewed_head else repr(reviewed_head)
    return (
        f"approved at stale head {reviewed_head_display} but current head is "
        f"{head_sha[:12]} -- deferring re-validation to merge_ready's carry-forward "
        f"check rather than {mergequeue_label!r} staying authorized on an unvalidated head",
        "stale_head_pending_carry_forward",
    )


def detect_mergequeue_not_approved(
    gh: GitHubLike,
    config: OrchestratorConfig,
    *,
    repo_root: Path | None = None,
    snapshot: DriftSnapshot | None = None,
) -> list[DriftItem]:
    mergequeue_label = config.auto_merge.mergequeue_label
    if not mergequeue_label:
        return []
    if repo_root is None:
        return []
    drift: list[DriftItem] = []
    pr_rows = snapshot.prs if snapshot is not None else _fetch_prs(gh)
    for pr in pr_rows:
        if is_queue_bot_pr(pr, config):
            continue
        if str(pr.get("state") or "").upper() != "OPEN":
            continue
        if mergequeue_label not in label_names(pr):
            continue
        if not str(pr.get("headRefName") or "").startswith(config.dispatch.branch_prefix):
            continue
        pr_number = pr.get("number")
        head_sha = pr.get("headRefOid")
        if pr_number is None or not head_sha:
            continue
        pr_number = int(pr_number)
        head_sha = str(head_sha)

        if _pr_review_approved_at_head(config, repo_root, pr_number, head_sha):
            continue

        issue_number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=config.dispatch.branch_prefix,
        )
        reason_detail, revoked_reason = _mergequeue_revocation_detail(
            config, repo_root, pr_number, head_sha, mergequeue_label
        )
        drift.append(
            DriftItem(
                kind="mergequeue_revoked",
                issue_number=issue_number,
                pr_number=pr_number,
                detail=(
                    f"PR #{pr_number} carries {mergequeue_label!r} but is not approved "
                    f"at its current head {head_sha[:12]} ({reason_detail}); revoking to close "
                    "the irrevocable-mergequeue gap (issue #819)"
                ),
                fix_actions=(f"remove label {mergequeue_label!r} from PR #{pr_number}",),
                remove_labels=(mergequeue_label,),
                mergequeue_revoked_reason=revoked_reason,
            )
        )
    return drift


def _latest_check_runs_by_name(
    check_runs: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    latest_by_name: dict[str, dict[str, Any]] = {}
    for run in check_runs:
        name = run.get("name")
        if not name:
            continue
        current = latest_by_name.get(name)
        if current is None or int(run.get("id") or 0) > int(current.get("id") or 0):
            latest_by_name[name] = run
    return latest_by_name


def detect_mergequeue_wedged(
    gh: GitHubLike,
    config: OrchestratorConfig,
    state: dict[str, Any],
    *,
    repo_root: Path | None = None,  # noqa: ARG001 -- signature parity with siblings
    now: datetime | None = None,
    snapshot: DriftSnapshot | None = None,
) -> list[DriftItem]:
    mergequeue_label = config.auto_merge.mergequeue_label
    if not mergequeue_label:
        return []
    wedge_hours = config.auto_merge.mergequeue_wedge_hours
    drift: list[DriftItem] = []
    prs_state = state.get("prs", {})
    if now is None:
        now = snapshot.now if snapshot is not None else _host.current().clock.now()
    issue_rows = snapshot.issues if snapshot is not None else _fetch_issue_list(gh)
    branch_validator = build_branch_issue_validator_from_issues(
        i for i in issue_rows if _issue_state(i) == "OPEN"
    )
    pr_rows = snapshot.prs if snapshot is not None else _fetch_prs(gh)
    for pr in pr_rows:
        if is_queue_bot_pr(pr, config):
            continue
        if str(pr.get("state") or "").upper() != "OPEN":
            continue
        names = label_names(pr)
        if mergequeue_label not in names:
            continue
        pr_number = pr.get("number")
        head_sha = pr.get("headRefOid")
        if pr_number is None or not head_sha:
            continue
        pr_number = int(pr_number)
        head_sha = str(head_sha)

        wedge_reason: str | None = None
        if "blocked" in names:
            check_runs = _check_runs_for_head(gh, snapshot, head_sha)
            if check_runs:
                latest_by_name = _latest_check_runs_by_name(check_runs)
                aviator_run = latest_by_name.get(AVIATOR_CHECK_NAME)
                if aviator_run is not None and aviator_run.get("conclusion") == "failure":
                    other_checks_green = all(
                        run.get("conclusion") == "success"
                        for name, run in latest_by_name.items()
                        if name != AVIATOR_CHECK_NAME
                    )
                    if not other_checks_green:
                        wedge_reason = "aviator_failure"

        if wedge_reason is None and wedge_hours > 0:
            pr_entry = prs_state.get(str(pr_number), {})
            mq_since = pr_entry.get("mergequeue_since")
            mq_head = pr_entry.get("mergequeue_head_sha")
            if mq_since and mq_head == head_sha:
                try:
                    since_dt = datetime.fromisoformat(str(mq_since))
                except (ValueError, TypeError):
                    since_dt = None
                if since_dt is not None:
                    if since_dt.tzinfo is None:
                        since_dt = since_dt.replace(tzinfo=UTC)
                    dwell_hours = (now - since_dt).total_seconds() / 3600.0
                    if dwell_hours > wedge_hours:
                        wedge_reason = "time_in_queue"

        if wedge_reason is None:
            continue

        issue_number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=config.dispatch.branch_prefix,
            branch_issue_validator=branch_validator,
        )
        fix_actions: list[str] = [f"remove label {mergequeue_label!r} from PR #{pr_number}"]
        add_labels: tuple[str, ...] = ()
        if issue_number is not None:
            fix_actions.append(f"escalate issue #{issue_number} to {config.labels.human_needed!r}")
            add_labels = (config.labels.human_needed,)
        if wedge_reason == "aviator_failure":
            detail = (
                f"PR #{pr_number} is wedged in Aviator's merge queue: it carries both "
                f"{mergequeue_label!r} and Aviator's 'blocked' label with "
                f"{AVIATOR_CHECK_NAME} completed FAILURE and a genuinely failing "
                "non-aviator check; escalating to a human (issue #1401)"
            )
        else:
            detail = (
                f"PR #{pr_number} has carried {mergequeue_label!r} for more than "
                f"{wedge_hours}h with no head movement and no merge; escalating to a "
                "human (issue #1401)"
            )
        drift.append(
            DriftItem(
                kind="mergequeue_wedged",
                issue_number=issue_number,
                pr_number=pr_number,
                detail=detail,
                fix_actions=tuple(fix_actions),
                remove_labels=(mergequeue_label,),
                add_labels=add_labels,
            )
        )
    return drift


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _closed_pr_superseded_by_newer_session(
    issue_entry: dict[str, Any] | None,
    pr_number: int,
    pr_closed_at: str | None,
    *,
    linked_pr_numbers: set[int] | None = None,
) -> bool:
    if not isinstance(issue_entry, dict):
        return False
    current_pr = issue_entry.get("pr_number")
    if current_pr is not None:
        try:
            current_pr_int = int(current_pr)
        except (TypeError, ValueError):
            current_pr_int = None
        if (
            current_pr_int is not None
            and current_pr_int != pr_number
            and linked_pr_numbers is not None
            and current_pr_int in linked_pr_numbers
        ):
            return True
    dispatched_at = issue_entry.get("dispatched_at")
    if dispatched_at and pr_closed_at:
        session_start = _parse_iso_utc(dispatched_at)
        closed_at = _parse_iso_utc(pr_closed_at)
        if session_start is not None and closed_at is not None and session_start > closed_at:
            return True
    return False


def detect_drift(
    gh: GitHubLike,
    state: dict[str, Any],
    config: OrchestratorConfig,
    *,
    repo_root: Path | None = None,
    skip_dead_session_sweep: bool = False,
    host_effects: bool = True,
    state_path: Path | None = None,
    now: datetime | None = None,
    snapshot: DriftSnapshot | None = None,
) -> list[DriftItem]:
    threshold = config.runtime.graphql_rate_limit_threshold
    sufficient, remaining, reset_at = gh.check_graphql_rate_limit(threshold)
    if not sufficient:
        raise GraphQLBudgetError(remaining, reset_at, threshold)
    if now is None:
        now = snapshot.now if snapshot is not None else _host.current().clock.now()

    labels_cfg = config.labels
    escalation_parked_labels = {
        _escalation_label(labels_cfg, _escalation_edge("escalated", reason_class))
        for reason_class in ESCALATION_REASON_CLASSES
    }
    if snapshot is not None:
        prs = list(snapshot.prs)
        issues = list(snapshot.issues)
    elif publishes_pull_requests(gh):
        prs = _fetch_prs(gh)
        issues = _fetch_issues(gh)
    else:
        prs = []
        issues = gh.issue_list(state="all")
    issues_by_number = {int(issue["number"]): issue for issue in issues if issue.get("number")}
    foreign_issues = host_routing.foreign_issue_numbers(issues, config)
    state_prs: dict[str, Any] = state.get("prs", {})
    for _local_entry in state_prs.values():
        _synth = synthesize_open_pr(_local_entry)
        if _synth is not None:
            prs.append(_synth)

    drift: list[DriftItem] = []
    prs_linking_issue: dict[int, list[dict[str, Any]]] = {}
    open_prs_by_issue: dict[int, list[dict[str, Any]]] = {}
    linked_pr_numbers_by_issue: dict[int, set[int]] = {}
    branch_validator = build_branch_issue_validator_from_issues(
        i for i in issues if _issue_state(i) == "OPEN"
    )
    for _pr in prs:
        _pr_num = _pr.get("number")
        if _pr_num is None:
            continue
        if is_queue_bot_pr(_pr, config):
            continue
        _issue_num = linked_issue_number(
            _pr,
            is_cross_repository=_pr.get("isCrossRepository"),
            branch_prefix=config.dispatch.branch_prefix,
            branch_issue_validator=branch_validator,
        )
        if _issue_num is not None:
            linked_pr_numbers_by_issue.setdefault(_issue_num, set()).add(int(_pr_num))
    issues_handled_by_session_relabel: set[int] = set()
    live_session_issue_numbers: set[int] = set()
    sidecar_issue_numbers: set[int] = set()
    issues_status_repaired: set[int] = set()

    for pr in prs:
        pr_number = pr.get("number")
        if pr_number is None:
            continue
        pr_number = int(pr_number)
        if is_queue_bot_pr(pr, config):
            continue
        gh_state = str(pr.get("state") or "").upper()
        issue_number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=config.dispatch.branch_prefix,
            branch_issue_validator=branch_validator,
        )
        if issue_number in foreign_issues:
            continue
        if issue_number is not None:
            prs_linking_issue.setdefault(issue_number, []).append(pr)
            if gh_state == "OPEN" and fleet_owns_pr(
                pr,
                label_names(issues_by_number.get(issue_number) or {}),
                state.get("issues", {}).get(str(issue_number)),
                config,
            ):
                open_prs_by_issue.setdefault(issue_number, []).append(pr)

        state_entry = state_prs.get(str(pr_number))

        if gh_state == "MERGED":
            state_status = (state_entry or {}).get("status")
            issue = issues_by_number.get(issue_number) if issue_number is not None else None
            issue_still_active = bool(issue is not None and label_names(issue) & labels_cfg.active)
            if state_status != "merged" or issue_still_active:
                fix_actions = [f"mark state prs[{pr_number}].status = 'merged'"]
                if issue_number is not None:
                    fix_actions.append(
                        f"finalize state issues[{issue_number}] via merged-issue field set"
                    )
                    if issue_still_active:
                        fix_actions.append(
                            f"transition issue #{issue_number} labels via 'merged' event"
                        )
                    fix_actions.append(f"close issue #{issue_number} on GitHub")
                drift.append(
                    DriftItem(
                        kind="merged_outside_orchestrator",
                        issue_number=issue_number,
                        pr_number=pr_number,
                        detail=(
                            f"PR #{pr_number} is MERGED on GitHub but state status is "
                            f"{state_status!r} and linked issue #{issue_number} still carries "
                            f"active labels"
                            if issue_still_active
                            else (
                                f"PR #{pr_number} is MERGED on GitHub but state status is "
                                f"{state_status!r}"
                            )
                        ),
                        fix_actions=tuple(fix_actions),
                    )
                )
        elif gh_state == "CLOSED":
            issue = issues_by_number.get(issue_number) if issue_number is not None else None
            issue_active_labels = label_names(issue) & labels_cfg.active if issue else set()
            issue_entry = (
                state.get("issues", {}).get(str(issue_number))
                if issue_number is not None
                else None
            )
            pr_closed_at = pr.get("closedAt")
            if (
                issue is not None
                and issue_active_labels
                and not (
                    issue_number is not None
                    and _closed_pr_superseded_by_newer_session(
                        issue_entry if isinstance(issue_entry, dict) else None,
                        pr_number,
                        pr_closed_at,
                        linked_pr_numbers=linked_pr_numbers_by_issue.get(issue_number),
                    )
                )
            ):
                drift.append(
                    DriftItem(
                        kind="closed_unmerged_pr_active_labels",
                        issue_number=issue_number,
                        pr_number=pr_number,
                        detail=(
                            f"PR #{pr_number} was closed without merging but issue "
                            f"#{issue_number} still carries active labels "
                            f"{sorted(issue_active_labels)}"
                        ),
                        fix_actions=tuple(
                            f"remove label '{label}' from issue #{issue_number}"
                            for label in sorted(issue_active_labels)
                        ),
                        remove_labels=tuple(sorted(issue_active_labels)),
                    )
                )
            state_status = (state_entry or {}).get("status")
            if state_entry is not None and state_status not in ("closed", "merged"):
                drift.append(
                    DriftItem(
                        kind="closed_unmerged_pr_state_converged",
                        issue_number=issue_number,
                        pr_number=pr_number,
                        detail=(
                            f"PR #{pr_number} is CLOSED (unmerged) on GitHub but "
                            f"state status is {state_status!r}; converging to 'closed'"
                        ),
                        fix_actions=(f"set state prs[{pr_number}].status = 'closed'",),
                        new_status="closed",
                    )
                )

            if issue is not None and _issue_state(issue) == "OPEN" and issue_number is not None:
                issue_status = issue_entry.get("status") if isinstance(issue_entry, dict) else None
                if (
                    issue_status in ACTIVE_STATE_STATUSES - DORMANT_CONVERGENCE_EXCLUDED_STATUSES
                    and not (
                        _closed_pr_superseded_by_newer_session(
                            issue_entry if isinstance(issue_entry, dict) else None,
                            pr_number,
                            pr_closed_at,
                            linked_pr_numbers=linked_pr_numbers_by_issue.get(issue_number),
                        )
                    )
                ):
                    drift.append(
                        DriftItem(
                            kind="closed_unmerged_pr_issue_state_converged",
                            issue_number=issue_number,
                            pr_number=pr_number,
                            detail=(
                                f"PR #{pr_number} is CLOSED (unmerged) on GitHub but "
                                f"linked issue #{issue_number} state status is "
                                f"{issue_status!r}; converging to dormant (no status)"
                            ),
                            fix_actions=(f"drop status key for issues[{issue_number}]",),
                            new_status=None,
                        )
                    )
        elif gh_state == "OPEN":
            if state_entry is not None and state_entry.get("status") is None:
                drift.append(
                    DriftItem(
                        kind="pr_status_normalized",
                        issue_number=issue_number,
                        pr_number=pr_number,
                        detail=(
                            f"PR #{pr_number} is tracked in state but has no status field; "
                            f"normalizing to {PASSIVE_OPEN_STATUS!r}"
                        ),
                        fix_actions=(
                            f"set state prs[{pr_number}].status = {PASSIVE_OPEN_STATUS!r}",
                        ),
                        new_status=PASSIVE_OPEN_STATUS,
                    )
                )

            if (
                issue_number is not None
                and issues_by_number.get(issue_number) is None
                and not (
                    isinstance(state_entry, dict)
                    and state_entry.get("issue_number") == issue_number
                )
            ):
                drift.append(
                    DriftItem(
                        kind="pr_linked_issue_not_in_repo",
                        issue_number=issue_number,
                        pr_number=pr_number,
                        detail=(
                            f"PR #{pr_number} has closing reference to issue "
                            f"#{issue_number}, but no such issue exists in this "
                            f"repo; the reference likely targets a sibling repo "
                            f"(cross-repo linkage failure, issue #1153)"
                        ),
                        fix_actions=(
                            f"surface cross-repo linkage failure for PR #{pr_number} "
                            f"(closing ref issue #{issue_number} not in this repo)",
                        ),
                    )
                )

    pr_numbers_on_github = {int(pr["number"]) for pr in prs if pr.get("number") is not None}
    for pr_number_str in state_prs:
        try:
            pr_number = int(pr_number_str)
        except ValueError:
            continue
        if pr_number not in pr_numbers_on_github:
            drift.append(
                DriftItem(
                    kind="state_pr_missing_on_github",
                    issue_number=state_prs[pr_number_str].get("issue_number"),
                    pr_number=pr_number,
                    detail=f"state has prs[{pr_number}] but gh reports no such PR",
                    fix_actions=(f"drop prs[{pr_number}] from state",),
                )
            )

    if repo_root is not None:
        reconcile_worker_sweep.sweep_worker_sessions(
            config=config,
            repo_root=repo_root,
            drift=drift,
            open_prs_by_issue=open_prs_by_issue,
            issues_by_number=issues_by_number,
            labels_cfg=labels_cfg,
            live_session_issue_numbers=live_session_issue_numbers,
            sidecar_issue_numbers=sidecar_issue_numbers,
            issues_handled_by_session_relabel=issues_handled_by_session_relabel,
            host_effects=host_effects,
            skip_dead_session_sweep=skip_dead_session_sweep,
            now=now,
        )

    for issue in issues:
        issue_number = int(issue["number"])
        if issue_number in foreign_issues:
            continue
        issue_labels = label_names(issue)
        active_present = issue_labels & labels_cfg.active
        terminal_present = issue_labels & labels_cfg.terminal

        tracked_entry = state.get("issues", {}).get(str(issue_number))
        tracked_status = tracked_entry.get("status") if isinstance(tracked_entry, dict) else None

        stale_terminal_labels = issue_labels & escalation_parked_labels
        if stale_terminal_labels and _issue_state(issue) == "OPEN":
            since_raw: str | None = None
            if isinstance(tracked_entry, dict):
                since_raw = tracked_entry.get("terminal_since") or tracked_entry.get(
                    "merged_pr_mention_flagged_at"
                )
            if not since_raw and state_path is not None:
                events = query_events(state_path, issue_number=issue_number)
                escalation_kinds = (
                    frozenset(ESCALATION_REASON_CLASS_BY_EVENT_KIND)
                    | DELIBERATELY_UNCLASSIFIED_ESCALATION_EVENT_KINDS
                )
                escalation_events = [e for e in events if e.get("kind") in escalation_kinds]
                if escalation_events:
                    since_raw = escalation_events[-1]["ts"]

            age_days: float | None = None
            if since_raw:
                try:
                    since_dt = datetime.fromisoformat(str(since_raw).replace("Z", "+00:00"))
                    age_days = (now - since_dt).total_seconds() / 86400.0
                except (ValueError, TypeError):
                    age_days = None

            threshold_days = config.reconcile_pass.terminal_state_alert_days
            if age_days is None or age_days >= threshold_days:
                stale_label = (
                    labels_cfg.human_needed
                    if labels_cfg.human_needed in stale_terminal_labels
                    else labels_cfg.operator_queue
                )
                detail = (
                    f"issue #{issue_number} has been parked in "
                    f"'{stale_label}' for {age_days:.1f} day(s)"
                    if age_days is not None
                    else (
                        f"issue #{issue_number} carries '{stale_label}' with no "
                        "recorded escalation timestamp (age never observed)"
                    )
                )
                drift.append(
                    DriftItem(
                        kind="terminal_state_stale",
                        issue_number=issue_number,
                        pr_number=None,
                        detail=detail,
                        fix_actions=(),
                    )
                )

        if tracked_status in SINK_STATUSES and _issue_state(issue) == "OPEN":
            repair_reason_class = _repair_reason_class(
                tracked_entry if isinstance(tracked_entry, dict) else None
            )
            expected_label = _escalation_label(
                labels_cfg, _escalation_edge(tracked_status, repair_reason_class)
            )
            needs_expected_label = (
                expected_label is not None and expected_label not in issue_labels
            )
            if needs_expected_label or active_present:
                fix_actions = []
                add_labels: tuple[str, ...] = ()
                if needs_expected_label:
                    fix_actions.append(f"add label '{expected_label}' to issue #{issue_number}")
                    add_labels = (expected_label,)
                for label in sorted(active_present):
                    fix_actions.append(f"remove label '{label}' from issue #{issue_number}")
                drift.append(
                    DriftItem(
                        kind="escalated_labels_converged",
                        issue_number=issue_number,
                        pr_number=None,
                        detail=(
                            f"issue #{issue_number} has status {tracked_status!r} in state but "
                            f"its labels {sorted(issue_labels)} do not reflect it; "
                            "converging labels from state ground truth"
                        ),
                        fix_actions=tuple(fix_actions),
                        remove_labels=tuple(sorted(active_present)),
                        add_labels=add_labels,
                    )
                )
            continue

        if (
            active_present
            and not terminal_present
            and not prs_linking_issue.get(issue_number)
            and issue_number not in issues_handled_by_session_relabel
            and issue_number not in live_session_issue_numbers
            and issue_number not in sidecar_issue_numbers
            and _issue_state(issue) == "OPEN"
        ):
            needs_ready = labels_cfg.ready not in issue_labels
            fix_actions = [
                f"remove label '{label}' from issue #{issue_number}"
                for label in sorted(active_present)
            ]
            add_labels: tuple[str, ...] = ()
            if needs_ready:
                fix_actions.append(f"add label '{labels_cfg.ready}' to issue #{issue_number}")
                add_labels = (labels_cfg.ready,)
            drift.append(
                DriftItem(
                    kind="issue_active_label_no_open_pr",
                    issue_number=issue_number,
                    pr_number=None,
                    detail=(
                        f"issue #{issue_number} carries active labels "
                        f"{sorted(active_present)} but no PR links to it"
                    ),
                    fix_actions=tuple(fix_actions),
                    remove_labels=tuple(sorted(active_present)),
                    add_labels=add_labels,
                )
            )

        open_prs = open_prs_by_issue.get(issue_number, [])
        if open_prs:
            stale_active = active_present - {labels_cfg.pr_open, labels_cfg.reviewing}
            needs_pr_open = labels_cfg.pr_open not in issue_labels
            if (
                (stale_active or needs_pr_open)
                and not terminal_present
                and issue_number not in issues_handled_by_session_relabel
                and issue_number not in live_session_issue_numbers
                and tracked_status not in _LABEL_CORROBORATING_STATUSES
                and _issue_state(issue) == "OPEN"
            ):
                pr_number = min(int(pr["number"]) for pr in open_prs)
                fix_actions = [
                    f"remove label '{label}' from issue #{issue_number}"
                    for label in sorted(stale_active)
                ]
                add_labels: tuple[str, ...] = ()
                if needs_pr_open:
                    fix_actions.append(
                        f"add label '{labels_cfg.pr_open}' to issue #{issue_number}"
                    )
                    add_labels = (labels_cfg.pr_open,)
                fix_actions.append(
                    f"set state issues[{issue_number}].status = {PASSIVE_OPEN_STATUS!r}"
                )
                drift.append(
                    DriftItem(
                        kind="issue_active_label_with_open_pr",
                        issue_number=issue_number,
                        pr_number=pr_number,
                        detail=(
                            f"issue #{issue_number} carries stale active labels "
                            f"{sorted(stale_active)} while open PR #{pr_number} links to it"
                            if stale_active
                            else (
                                f"issue #{issue_number} has no active agent label while "
                                f"open PR #{pr_number} links to it"
                            )
                        ),
                        fix_actions=tuple(fix_actions),
                        remove_labels=tuple(sorted(stale_active)),
                        add_labels=add_labels,
                        new_status=PASSIVE_OPEN_STATUS,
                    )
                )
                issues_status_repaired.add(issue_number)

        if (
            open_prs
            and _issue_state(issue) == "OPEN"
            and isinstance(tracked_entry, dict)
            and issue_number not in issues_status_repaired
        ):
            current_open_pr = min(int(pr["number"]) for pr in open_prs)
            cached_pr_raw = tracked_entry.get("pr_number")
            try:
                cached_pr = int(cached_pr_raw) if cached_pr_raw is not None else None
            except (TypeError, ValueError):
                cached_pr = None
            if cached_pr != current_open_pr:
                drift.append(
                    DriftItem(
                        kind="stale_issue_pr_number",
                        issue_number=issue_number,
                        pr_number=current_open_pr,
                        detail=(
                            f"issue #{issue_number} state pr_number is {cached_pr_raw!r} "
                            f"but open PR #{current_open_pr} links to it"
                        ),
                        fix_actions=(
                            f"set state issues[{issue_number}].pr_number = "
                            f"{current_open_pr} (was {cached_pr_raw!r})",
                        ),
                    )
                )

        if terminal_present and active_present:
            drift.append(
                DriftItem(
                    kind="done_label_with_active_labels",
                    issue_number=issue_number,
                    pr_number=None,
                    detail=(
                        f"issue #{issue_number} has terminal labels {sorted(terminal_present)} "
                        f"and active labels {sorted(active_present)} simultaneously"
                    ),
                    fix_actions=tuple(
                        f"remove label '{label}' from issue #{issue_number}"
                        for label in sorted(active_present)
                    ),
                    remove_labels=tuple(sorted(active_present)),
                )
            )

    state_issues: dict[str, Any] = state.get("issues", {})
    for issue_number_str, entry in state_issues.items():
        if not isinstance(entry, dict):
            continue
        try:
            issue_number = int(issue_number_str)
        except ValueError:
            continue
        status = entry.get("status")
        if status == "dispatch_pending" and is_claim_stale(entry.get("dispatch_pending_at")):
            drift.append(
                DriftItem(
                    kind="stale_dispatch_pending_claim",
                    issue_number=issue_number,
                    pr_number=None,
                    detail=(
                        f"issue #{issue_number} has a stale dispatch_pending claim "
                        f"(crashed phase-2) and should be re-dispatchable"
                    ),
                    fix_actions=(f"clear dispatch_pending claim for issue #{issue_number}",),
                )
            )

    for issue_number_str, entry in state_issues.items():
        if not isinstance(entry, dict):
            continue
        try:
            issue_number = int(issue_number_str)
        except ValueError:
            continue
        status = entry.get("status")
        if status not in ACTIVE_STATE_STATUSES:
            continue
        issue = issues_by_number.get(issue_number)
        if issue is None or _issue_state(issue) != "CLOSED":
            continue
        issue_labels = label_names(issue)
        active_labels = issue_labels & labels_cfg.active
        terminal_present = issue_labels & labels_cfg.terminal
        remove_labels = () if terminal_present else tuple(sorted(active_labels))
        fix_actions = [f"set state issues[{issue_number}].status = 'closed'"]
        for label in remove_labels:
            fix_actions.append(f"remove label '{label}' from issue #{issue_number}")
        drift.append(
            DriftItem(
                kind="state_active_status_issue_closed",
                issue_number=issue_number,
                pr_number=None,
                detail=(
                    f"issue #{issue_number} is CLOSED on GitHub but state status is {status!r}"
                ),
                fix_actions=tuple(fix_actions),
                remove_labels=remove_labels,
            )
        )

    untrusted_open_pr_by_issue: dict[int, list[int]] = {}
    for _pr_number_str, _pr_entry in state_prs.items():
        if not isinstance(_pr_entry, dict):
            continue
        try:
            _tracked_pr_number = int(_pr_number_str)
        except ValueError:
            continue
        if _tracked_pr_number in pr_numbers_on_github:
            continue
        _tracked_issue_number = _pr_entry.get("issue_number")
        if _tracked_issue_number is None:
            continue
        if _pr_entry.get("status") in ("closed", "merged"):
            continue
        untrusted_open_pr_by_issue.setdefault(int(_tracked_issue_number), []).append(
            _tracked_pr_number
        )
    issue_status_normalization_deferred: dict[int, list[int]] = {}

    for issue_number_str, entry in state_issues.items():
        if not isinstance(entry, dict):
            continue
        try:
            issue_number = int(issue_number_str)
        except ValueError:
            continue
        if issue_number in issues_status_repaired:
            continue
        current_status = entry.get("status")
        if current_status in ORCHESTRATOR_OWNED_ISSUE_STATUSES:
            continue
        issue = issues_by_number.get(issue_number)
        if issue is None:
            continue
        if _issue_state(issue) == "CLOSED":
            target_status: str | None = "closed"
        elif open_prs_by_issue.get(issue_number):
            target_status = PASSIVE_OPEN_STATUS
        elif untrusted_open_pr_by_issue.get(issue_number):
            issue_status_normalization_deferred[issue_number] = sorted(
                untrusted_open_pr_by_issue[issue_number]
            )
            continue
        else:
            target_status = None
        if target_status == current_status:
            continue
        drift.append(
            DriftItem(
                kind="issue_status_normalized",
                issue_number=issue_number,
                pr_number=None,
                detail=(
                    f"issue #{issue_number} has status {current_status!r}, which no "
                    f"code path in the orchestrator ever assigns; normalizing to "
                    f"{target_status!r}"
                ),
                fix_actions=(
                    f"set state issues[{issue_number}].status = {target_status!r} "
                    f"(was {current_status!r})",
                ),
                new_status=target_status,
            )
        )

    if issue_status_normalization_deferred:
        logger.warning(
            "[repo=%s] issue_status_normalized deferred for %d issue(s) whose "
            "state-tracked open PR(s) are absent from this pass's PR "
            "snapshot: %s",
            _repo_slug(gh),
            len(issue_status_normalization_deferred),
            issue_status_normalization_deferred,
        )
        drift.append(
            DriftItem(
                kind="snapshot_truncated",
                issue_number=None,
                pr_number=None,
                detail=(
                    "issue_status_normalized deferred its None-outcome for "
                    f"{len(issue_status_normalization_deferred)} issue(s) "
                    f"{sorted(issue_status_normalization_deferred)}: state.json "
                    "tracks an open PR for each that is absent from this "
                    "pass's PR snapshot"
                ),
                fix_actions=(
                    "issue_status_normalized skipped these issues' None-outcome "
                    "rather than normalizing away a possibly-stale status; "
                    "re-run once the tracked PR reappears in the snapshot or "
                    "its state record converges to closed/merged",
                    "see issue #859",
                ),
            )
        )

    return drift


def apply_fixes(
    gh: GitHubLike,
    state: dict[str, Any],
    drift: list[DriftItem],
    config: OrchestratorConfig,
    *,
    repo_root: Path | None = None,
    state_path: Path | None = None,
) -> dict[str, Any]:
    new_issues: dict[str, Any] = dict(state.get("issues", {}))
    new_prs: dict[str, Any] = dict(state.get("prs", {}))
    new_state: dict[str, Any] = {**state, "issues": new_issues, "prs": new_prs}
    repo_name = repo_root.name if repo_root is not None else None

    alive_pr_numbers: set[int] = set()
    if repo_root is not None:
        reviews_dir = resolved_layout(config, repo_root).reviews_dir
        from .worker import _alive_review_worker_issue_numbers

        alive_pr_numbers = _alive_review_worker_issue_numbers(reviews_dir)

    for item in drift:
        if item.kind == "merged_outside_orchestrator":
            if item.pr_number is not None and item.pr_number in alive_pr_numbers:
                continue
            if item.pr_number is not None:
                pr_key = str(item.pr_number)
                existing_pr = new_prs.get(pr_key, {})
                new_pr_state = {
                    **without_review_dispatch_claim(existing_pr),
                    "number": item.pr_number,
                    "status": "merged",
                }
                if item.issue_number is not None:
                    new_pr_state["issue_number"] = item.issue_number
                if existing_pr.get("status") != "merged":
                    new_pr_state["merged_at"] = utc_now()
                new_prs[pr_key] = new_pr_state

                if repo_root is not None:
                    layout_view = resolved_layout(config, repo_root)
                    checkout_removed = remove_review_checkout(
                        repo_root,
                        item.pr_number,
                        reviews_dir=layout_view.reviews_dir,
                        **review_checkout_kwargs(
                            layout_view.reviews_dir,
                            layout_view.review_checkouts,
                            layout_view.legacy_review_checkouts,
                        ),
                    )
                    checkout_action = (
                        f"remove review checkout for PR #{item.pr_number}: "
                        f"{'ok' if checkout_removed else 'failed'}"
                    )
                else:
                    checkout_action = (
                        f"remove review checkout for PR #{item.pr_number}: skipped (no repo_root)"
                    )
                fix_actions = list(item.fix_actions) + [
                    checkout_action,
                    f"clear review-dispatch fields for prs[{item.pr_number}]",
                ]
                item = DriftItem(
                    kind=item.kind,
                    issue_number=item.issue_number,
                    pr_number=item.pr_number,
                    detail=item.detail,
                    fix_actions=tuple(fix_actions),
                    remove_labels=item.remove_labels,
                    add_labels=item.add_labels,
                )
            if item.issue_number is not None:
                issue_key = str(item.issue_number)
                new_issues[issue_key] = _merged_issue_fields(
                    new_issues.get(issue_key, {}), item.issue_number
                )
                result = transition(
                    gh,
                    config.labels,
                    item.issue_number,
                    "merged",
                    state_path=state_path,
                    repo=repo_name,
                    pr_number=item.pr_number,
                    cause=item.kind,
                )
                fix_actions = list(item.fix_actions)
                if result.outcome != TransitionOutcome.APPLIED:
                    fix_actions.append(
                        f"transition outcome: {result.outcome.value}, "
                        f"add_failures: {result.add_failures}, "
                        f"remove_failures: {result.remove_failures}"
                    )
                    item = DriftItem(
                        kind=item.kind,
                        issue_number=item.issue_number,
                        pr_number=item.pr_number,
                        detail=item.detail,
                        fix_actions=tuple(fix_actions),
                        remove_labels=item.remove_labels,
                        add_labels=item.add_labels,
                    )
                gh.close_issue(item.issue_number)

        elif item.kind == "closed_unmerged_pr_active_labels":
            if item.pr_number is not None and item.pr_number in alive_pr_numbers:
                continue
            if item.pr_number is not None:
                pr_key = str(item.pr_number)
                if pr_key in new_prs:
                    new_prs[pr_key] = without_review_dispatch_claim(new_prs[pr_key])
                if repo_root is not None:
                    layout_view = resolved_layout(config, repo_root)
                    checkout_removed = remove_review_checkout(
                        repo_root,
                        item.pr_number,
                        reviews_dir=layout_view.reviews_dir,
                        **review_checkout_kwargs(
                            layout_view.reviews_dir,
                            layout_view.review_checkouts,
                            layout_view.legacy_review_checkouts,
                        ),
                    )
                    checkout_action = (
                        f"remove review checkout for PR #{item.pr_number}: "
                        f"{'ok' if checkout_removed else 'failed'}"
                    )
                else:
                    checkout_action = (
                        f"remove review checkout for PR #{item.pr_number}: skipped (no repo_root)"
                    )
            if item.issue_number is not None:
                # write-gate-exempt(issue=2226): apply_fixes is out-of-wave raw territory (no write_gate param; reachable only when fix and not dry_run — the gh client owns dry-run).
                label_result = apply_issue_labels(
                    gh,
                    config.labels,
                    item.issue_number,
                    remove=item.remove_labels,
                    to_state="closed",
                    state_path=state_path,
                    repo=repo_name,
                    pr_number=item.pr_number,
                    cause=item.kind,
                )
                label_ok = label_result.ok
                fix_actions = list(item.fix_actions)
                if item.pr_number is not None:
                    fix_actions.extend(
                        [
                            checkout_action,
                            f"clear review-dispatch fields for prs[{item.pr_number}]",
                        ]
                    )
                if not label_ok:
                    fix_actions.append("label_write_failed: true")
                if fix_actions != list(item.fix_actions):
                    item = DriftItem(
                        kind=item.kind,
                        issue_number=item.issue_number,
                        pr_number=item.pr_number,
                        detail=item.detail,
                        fix_actions=tuple(fix_actions),
                        remove_labels=item.remove_labels,
                        add_labels=item.add_labels,
                    )

        elif item.kind == "state_pr_missing_on_github":
            if item.pr_number is not None:
                new_prs.pop(str(item.pr_number), None)

        elif item.kind == "closed_unmerged_pr_state_converged":
            if item.pr_number is not None:
                pr_key = str(item.pr_number)
                existing_pr = new_prs.get(pr_key, {})
                new_prs[pr_key] = {
                    **without_review_dispatch_claim(existing_pr),
                    "number": item.pr_number,
                    "status": "closed",
                }
                if item.issue_number is not None:
                    new_prs[pr_key]["issue_number"] = item.issue_number

        elif item.kind == "closed_unmerged_pr_issue_state_converged":
            if item.issue_number is not None:
                issue_key = str(item.issue_number)
                existing_issue = new_issues.get(issue_key, {})
                new_issues[issue_key] = {k: v for k, v in existing_issue.items() if k != "status"}

        elif item.kind in (
            "issue_active_label_no_open_pr",
            "done_label_with_active_labels",
            "escalated_labels_converged",
        ):
            if item.issue_number is not None:
                # write-gate-exempt(issue=2226): apply_fixes is out-of-wave raw territory (no write_gate param; reachable only when fix and not dry_run — the gh client owns dry-run).
                label_result = apply_issue_labels(
                    gh,
                    config.labels,
                    item.issue_number,
                    add=item.add_labels,
                    remove=item.remove_labels,
                    to_state="done" if item.kind == "done_label_with_active_labels" else None,
                    state_path=state_path,
                    repo=repo_name,
                    pr_number=item.pr_number,
                    cause=item.kind,
                )
                label_ok = label_result.ok
                fix_actions = list(item.fix_actions)
                if not label_ok:
                    fix_actions.append("label_write_failed: true")
                    item = DriftItem(
                        kind=item.kind,
                        issue_number=item.issue_number,
                        pr_number=item.pr_number,
                        detail=item.detail,
                        fix_actions=tuple(fix_actions),
                        remove_labels=item.remove_labels,
                        add_labels=item.add_labels,
                    )

        elif item.kind == "issue_active_label_with_open_pr":
            if item.issue_number is not None:
                # write-gate-exempt(issue=2226): apply_fixes is out-of-wave raw territory (no write_gate param; reachable only when fix and not dry_run — the gh client owns dry-run).
                label_result = apply_issue_labels(
                    gh,
                    config.labels,
                    item.issue_number,
                    add=item.add_labels,
                    remove=item.remove_labels,
                    state_path=state_path,
                    repo=repo_name,
                    pr_number=item.pr_number,
                    cause=item.kind,
                )
                label_ok = label_result.ok

                issue_key = str(item.issue_number)
                existing_issue = new_issues.get(issue_key, {})
                new_issue = {
                    **existing_issue,
                    "number": item.issue_number,
                    "status": item.new_status or PASSIVE_OPEN_STATUS,
                    "merge_alert": "OK",
                }
                if item.pr_number is not None:
                    new_issue["pr_number"] = item.pr_number
                new_issue.pop("worker_pid", None)
                new_issue.pop("worker_process_start_time", None)
                new_issues[issue_key] = new_issue

                fix_actions = list(item.fix_actions)
                if not label_ok:
                    fix_actions.append("label_write_failed: true")
                    item = DriftItem(
                        kind=item.kind,
                        issue_number=item.issue_number,
                        pr_number=item.pr_number,
                        detail=item.detail,
                        fix_actions=tuple(fix_actions),
                        remove_labels=item.remove_labels,
                        add_labels=item.add_labels,
                    )

        elif item.kind in ("aviator_stale_blocked", "mergequeue_revoked"):
            if item.pr_number is not None:
                label_ok = True
                for label in item.remove_labels:
                    if not gh.remove_pr_label(item.pr_number, label):
                        label_ok = False
                for label in item.add_labels:
                    if not gh.add_pr_label(item.pr_number, label):
                        label_ok = False
                fix_actions = list(item.fix_actions)
                if not label_ok:
                    fix_actions.append("label_write_failed: true")
                    item = DriftItem(
                        kind=item.kind,
                        issue_number=item.issue_number,
                        pr_number=item.pr_number,
                        detail=item.detail,
                        fix_actions=tuple(fix_actions),
                        remove_labels=item.remove_labels,
                        add_labels=item.add_labels,
                        mergequeue_revoked_reason=item.mergequeue_revoked_reason,
                    )
                if (
                    item.kind == "mergequeue_revoked"
                    and item.mergequeue_revoked_reason is not None
                ):
                    pr_key = str(item.pr_number)
                    existing_pr = new_prs.get(pr_key, {})
                    new_prs[pr_key] = {
                        **existing_pr,
                        "mergequeue_revoked_reason": item.mergequeue_revoked_reason,
                    }

        elif item.kind == "mergequeue_wedged":
            fix_actions = list(item.fix_actions)
            if item.pr_number is not None:
                label_ok = True
                for label in item.remove_labels:
                    if not gh.remove_pr_label(item.pr_number, label):
                        label_ok = False
                if not label_ok:
                    fix_actions.append("label_write_failed: true")
                pr_key = str(item.pr_number)
                existing_pr = new_prs.get(pr_key, {})
                if existing_pr:
                    new_prs[pr_key] = {
                        k: v for k, v in existing_pr.items() if k not in MERGEQUEUE_DWELL_FIELDS
                    }
                    if label_ok:
                        new_prs[pr_key]["mergequeue_revoked_reason"] = MERGEQUEUE_WEDGED_REVOKE
            if item.issue_number is not None:
                _escalate_issue(
                    new_state,
                    item.issue_number,
                    reason="mergequeue_wedged",
                    reason_class="judgment",
                )
                edge = _escalation_edge("escalated", "judgment")
                # write-gate-exempt(issue=2226): apply_fixes is out-of-wave raw territory (no write_gate param; reachable only when `fix and not dry_run`).
                label_result = transition(
                    gh,
                    config.labels,
                    item.issue_number,
                    edge,
                    state_path=state_path,
                    repo=repo_name,
                    pr_number=item.pr_number,
                    cause=item.kind,
                )
                label_ok = label_result.ok
                if not label_ok:
                    fix_actions.append("label_write_failed: true")
            item = DriftItem(
                kind=item.kind,
                issue_number=item.issue_number,
                pr_number=item.pr_number,
                detail=item.detail,
                fix_actions=tuple(fix_actions),
                remove_labels=item.remove_labels,
                add_labels=item.add_labels,
            )

        elif item.kind == "stale_dispatch_pending_claim":
            if item.issue_number is not None:
                issue_key = str(item.issue_number)
                new_issues.pop(issue_key, None)

        elif item.kind == "issue_status_normalized":
            if item.issue_number is not None:
                issue_key = str(item.issue_number)
                existing_issue = new_issues.get(issue_key, {})
                if item.new_status is None:
                    new_issues[issue_key] = {
                        k: v for k, v in existing_issue.items() if k != "status"
                    }
                else:
                    new_issues[issue_key] = {**existing_issue, "status": item.new_status}

        elif item.kind == "stale_issue_pr_number":
            if item.issue_number is not None and item.pr_number is not None:
                issue_key = str(item.issue_number)
                existing_issue = new_issues.get(issue_key, {})
                new_issues[issue_key] = {
                    **existing_issue,
                    "number": item.issue_number,
                    "pr_number": item.pr_number,
                }

        elif item.kind == "pr_status_normalized":
            if item.pr_number is not None and item.new_status is not None:
                pr_key = str(item.pr_number)
                existing_pr = new_prs.get(pr_key, {})
                new_prs[pr_key] = {**existing_pr, "status": item.new_status}

        elif item.kind == "pr_linked_issue_not_in_repo":
            if item.pr_number is not None:
                pr_key = str(item.pr_number)
                existing_pr = new_prs.get(pr_key, {})
                pr_entry = {**existing_pr, "number": item.pr_number}
                if item.issue_number is not None:
                    pr_entry["issue_number"] = item.issue_number
                new_prs[pr_key] = pr_entry

        elif item.kind == "state_active_status_issue_closed":
            if item.issue_number is not None:
                issue_key = str(item.issue_number)
                existing_issue = new_issues.get(issue_key, {})
                new_issues[issue_key] = {**existing_issue, "status": "closed"}
                # write-gate-exempt(issue=2226): apply_fixes is out-of-wave raw territory (no write_gate param; reachable only when fix and not dry_run — the gh client owns dry-run).
                label_result = apply_issue_labels(
                    gh,
                    config.labels,
                    item.issue_number,
                    remove=item.remove_labels,
                    to_state="closed",
                    state_path=state_path,
                    repo=repo_name,
                    pr_number=item.pr_number,
                    cause=item.kind,
                )
                label_ok = label_result.ok
                fix_actions = list(item.fix_actions)
                if not label_ok:
                    fix_actions.append("label_write_failed: true")
                    item = DriftItem(
                        kind=item.kind,
                        issue_number=item.issue_number,
                        pr_number=item.pr_number,
                        detail=item.detail,
                        fix_actions=tuple(fix_actions),
                        remove_labels=item.remove_labels,
                        add_labels=item.add_labels,
                    )

        elif item.kind == "provider_throttle_detected":
            for action in item.fix_actions:
                if action.startswith("set throttled_until="):
                    throttled_until = action.split("=", 1)[1]
                    new_state = set_throttled_until(
                        new_state,
                        throttled_until,
                        source="reconcile_apply_fixes",
                        reason=item.throttle_reason,
                        adapter_kind=item.throttle_adapter_kind,
                        harness=item.throttle_harness,
                        model=item.throttle_model,
                        state_path=state_path,
                    )
                    break

        elif item.kind == "dead_worker_failure_kind":
            if item.issue_number is not None and item.failure_kind is not None:
                issue_key = str(item.issue_number)
                persisted = worker_fate.persist_failure(
                    new_state,
                    item.issue_number,
                    worker_fate.FailureEvidence(
                        kind=item.failure_kind, throttled_until=None, fresh=True
                    ),
                    adapter_kind=None,
                    now=datetime.now(UTC),
                    source="reconcile_apply_fixes",
                )
                stamped_issue = persisted.get("issues", {}).get(issue_key)
                if isinstance(stamped_issue, dict) and issue_key in new_issues:
                    new_issues[issue_key] = stamped_issue

        elif item.kind == "session_failed_escalated":
            if item.issue_number is not None:
                deterministic_judgment = (
                    item.failure_kind in DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS
                )
                reason_class = "judgment" if deterministic_judgment else "mechanical"
                edge = _escalation_edge("redispatch_escalated", reason_class)
                result = transition(
                    gh,
                    config.labels,
                    item.issue_number,
                    edge,
                    state_path=state_path,
                    repo=repo_name,
                    pr_number=item.pr_number,
                    cause=item.kind,
                )
                fix_actions = list(item.fix_actions)
                if result.outcome != TransitionOutcome.APPLIED:
                    fix_actions.append(
                        f"transition outcome: {result.outcome.value}, "
                        f"add_failures: {result.add_failures}, "
                        f"remove_failures: {result.remove_failures}"
                    )
                    item = DriftItem(
                        kind=item.kind,
                        issue_number=item.issue_number,
                        pr_number=item.pr_number,
                        detail=item.detail,
                        fix_actions=tuple(fix_actions),
                        remove_labels=item.remove_labels,
                        add_labels=item.add_labels,
                    )

        elif item.kind == "session_unpublished_work_salvaged" and publishes_pull_requests(gh):
            if item.issue_number is not None and item.branch and item.base_branch:
                item = reconcile_salvage.apply_unpublished_work_salvage(
                    gh, config, item, state_path=state_path
                )

        elif item.kind == "session_failed_relabeled":
            if item.issue_number is not None:
                # write-gate-exempt(issue=2226): apply_fixes is out-of-wave raw territory (no write_gate param; reachable only when `fix and not dry_run`).
                label_result = apply_issue_labels(
                    gh,
                    config.labels,
                    item.issue_number,
                    add=item.add_labels,
                    remove=item.remove_labels,
                    to_state="ready",
                    state_path=state_path,
                    repo=repo_name,
                    cause=item.reason or item.kind,
                )
                label_ok = label_result.ok
                fix_actions = list(item.fix_actions)
                if not label_ok:
                    fix_actions.append("label_write_failed: true")
                    item = DriftItem(
                        kind=item.kind,
                        issue_number=item.issue_number,
                        pr_number=item.pr_number,
                        reason=item.reason,
                        failure_kind=item.failure_kind,
                        detail=item.detail,
                        fix_actions=tuple(fix_actions),
                        remove_labels=item.remove_labels,
                        add_labels=item.add_labels,
                    )

        reconcile_payload: dict[str, Any] = {
            "kind": item.kind,
            "issue_number": item.issue_number,
            "pr_number": item.pr_number,
            "fix_actions": list(item.fix_actions),
            "detail": item.detail,
        }
        if item.reason is not None:
            reconcile_payload["reason"] = item.reason
        if item.failure_kind is not None:
            reconcile_payload["failure_kind"] = item.failure_kind
        if item.mergequeue_revoked_reason is not None:
            reconcile_payload["mergequeue_revoked_reason"] = item.mergequeue_revoked_reason
        new_state = append_event(
            new_state,
            "reconcile",
            reconcile_payload,
            state_path=state_path,
        )

    return new_state
