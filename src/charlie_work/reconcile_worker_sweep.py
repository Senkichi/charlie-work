from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import worker_fate
from .config import (
    DETERMINISTIC_ESCALATION_FAILURE_KINDS,
    DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS,
    LabelConfig,
    OrchestratorConfig,
)
from .github import label_names
from .paths import resolved_layout, runtime_paths
from .process_utils import kill_process_tree
from .role_quota_ledger import role_key_for_view
from .worktree import (
    WorktreeState,
    inspect_worktree_state,
    resolve_base_branch_name,
)

if TYPE_CHECKING:
    from charlie_work.reconcile import DriftItem

logger = logging.getLogger(__name__)


def sweep_worker_sessions(
    *,
    config: OrchestratorConfig,
    repo_root: Path,
    drift: list[DriftItem],
    open_prs_by_issue: dict[int, list[dict[str, Any]]],
    issues_by_number: dict[int, Any],
    labels_cfg: LabelConfig,
    live_session_issue_numbers: set[int],
    sidecar_issue_numbers: set[int],
    issues_handled_by_session_relabel: set[int],
    host_effects: bool,
    skip_dead_session_sweep: bool,
    now: datetime,
) -> datetime:
    from .post_mortem import classify_and_record
    from .reconcile import DriftItem, _issue_state
    from .worker import (
        _log_is_stalled_at_shim,
        is_worker_confirmed_dead,
        iter_workers,
        real_activity_probe_for,
    )

    sessions_dir = resolved_layout(config, repo_root).sessions_dir
    state_dir_root = runtime_paths(repo_root, config.runtime.state_dir).root
    if sessions_dir.is_dir():
        for w in iter_workers(sessions_dir):
            sidecar_issue_numbers.add(w.issue_number)
            if w.is_alive():
                live_session_issue_numbers.add(w.issue_number)

            if host_effects and w.error is None and w.is_alive():
                now = datetime.now(UTC)
                log_path = Path(w.log_path)
                probe = real_activity_probe_for(w, config, now)
                if _log_is_stalled_at_shim(
                    log_path,
                    config.watchdog.launch_stall_grace_minutes,
                    now,
                    real_activity_probe=probe,
                ):
                    profile = worker_fate.profile_for(w.adapter_kind)
                    if profile is not None and profile.record_failure is not None:
                        profile.record_failure(
                            sessions_dir,
                            w.issue_number,
                            fallback_kind="launch_stalled",
                            config=config,
                        )

                    if w.pid is not None:
                        kill_process_tree(w.pid, w.process_start_time)
                        logger.warning(
                            "reconcile_launch_stall_kill issue=%s pid=%s open_pr=%s",
                            w.issue_number,
                            w.pid,
                            w.issue_number in open_prs_by_issue,
                        )

                    w.reap_sidecar(
                        sessions_dir,
                        api_config=config.api_worker,
                        state_dir=state_dir_root,
                    )
                    sidecar_issue_numbers.discard(w.issue_number)

                    if w.issue_number not in open_prs_by_issue:
                        issue = issues_by_number.get(w.issue_number)
                        if issue:
                            issue_labels = label_names(issue)
                            active_labels = issue_labels & labels_cfg.active
                            if active_labels and _issue_state(issue) == "OPEN":
                                fix_actions = [
                                    f"remove label '{label}' from issue #{w.issue_number}"
                                    for label in sorted(active_labels)
                                ]
                                add_labels: tuple[str, ...] = ()
                                if labels_cfg.ready not in issue_labels:
                                    fix_actions.append(
                                        f"add label '{labels_cfg.ready}' to issue #{w.issue_number}"
                                    )
                                    add_labels = (labels_cfg.ready,)

                                activity_payload = probe.to_payload()
                                drift.append(
                                    DriftItem(
                                        kind="session_failed_relabeled",
                                        issue_number=w.issue_number,
                                        pr_number=None,
                                        reason="launch_stalled_no_open_pr",
                                        failure_kind="launch_stalled",
                                        detail=(
                                            f"issue #{w.issue_number} session launch_stalled "
                                            f"(hung at shim marker), activity_sources={json.dumps(activity_payload)}, "
                                            f"no open PR, reconciling labels from {sorted(active_labels)} to dispatchable"
                                        ),
                                        fix_actions=tuple(fix_actions),
                                        remove_labels=tuple(sorted(active_labels)),
                                        add_labels=add_labels,
                                    )
                                )
                                issues_handled_by_session_relabel.add(w.issue_number)

            if (
                host_effects
                and not skip_dead_session_sweep
                and w.error is None
                and is_worker_confirmed_dead(
                    w,
                    config,
                    now,
                    sessions_dir,
                    persist_inconclusive_probe_counter=True,
                )
            ):
                worktree_path = Path(w.worktree_path)
                inspection = inspect_worktree_state(
                    worktree_path,
                    config.dispatch.base_ref,
                    config.dispatch.injected_paths,
                    config.dispatch.materialize_dirs,
                )
                is_completed = inspection.state == WorktreeState.COMPLETED
                profile = worker_fate.profile_for(w.adapter_kind)

                if is_completed:
                    if profile is not None and profile.record_failure is not None:
                        failure_kind, throttled_until = profile.record_failure(
                            sessions_dir,
                            w.issue_number,
                            fallback_kind="unpublished_work",
                            config=config,
                            session_completed=True,
                        )
                    else:
                        failure_kind, throttled_until = None, None
                    classify_and_record(sessions_dir, config, w, now=datetime.now(UTC))
                else:
                    classify_and_record(sessions_dir, config, w, now=datetime.now(UTC))
                    fallback_kind = (
                        "stalled" if inspection.state != WorktreeState.UNKNOWN else None
                    )
                    if profile is not None and profile.record_failure is not None:
                        failure_kind, throttled_until = profile.record_failure(
                            sessions_dir,
                            w.issue_number,
                            fallback_kind=fallback_kind,
                            config=config,
                        )
                    else:
                        failure_kind, throttled_until = None, None

                if failure_kind:
                    drift.append(
                        DriftItem(
                            kind="dead_worker_failure_kind",
                            issue_number=w.issue_number,
                            pr_number=None,
                            detail=(
                                f"issue #{w.issue_number} dead worker classified "
                                f"failure_kind={failure_kind}"
                            ),
                            fix_actions=(f"stamp dead_worker_failure_kind={failure_kind}",),
                            failure_kind=failure_kind,
                        )
                    )

                if failure_kind and throttled_until:
                    throttle_harness, throttle_model = role_key_for_view(sessions_dir, w)
                    drift.append(
                        DriftItem(
                            kind="provider_throttle_detected",
                            issue_number=w.issue_number,
                            pr_number=None,
                            detail=(
                                f"issue #{w.issue_number} session died with "
                                f"{failure_kind}, throttling until {throttled_until}"
                            ),
                            fix_actions=(f"set throttled_until={throttled_until}",),
                            throttle_reason=failure_kind,
                            throttle_adapter_kind=w.adapter_kind,
                            throttle_harness=throttle_harness,
                            throttle_model=throttle_model,
                        )
                    )

                w.reap_sidecar(
                    sessions_dir,
                    api_config=config.api_worker,
                    state_dir=state_dir_root,
                )
                sidecar_issue_numbers.discard(w.issue_number)

                if w.issue_number not in open_prs_by_issue:
                    issue = issues_by_number.get(w.issue_number)
                    if issue and _issue_state(issue) == "OPEN":
                        issue_labels = label_names(issue)
                        active_labels = issue_labels & labels_cfg.active
                        if active_labels and (
                            failure_kind in DETERMINISTIC_ESCALATION_FAILURE_KINDS
                            or failure_kind in DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS
                        ):
                            drift.append(
                                DriftItem(
                                    kind="session_failed_escalated",
                                    issue_number=w.issue_number,
                                    pr_number=None,
                                    detail=(
                                        f"issue #{w.issue_number} session died with "
                                        f"deterministic failure ({failure_kind}), no open PR; "
                                        f"suppressing relabel-to-ready, escalating instead"
                                    ),
                                    fix_actions=(
                                        f"transition issue #{w.issue_number} labels via "
                                        "'redispatch_escalated' event",
                                    ),
                                    failure_kind=failure_kind,
                                )
                            )
                            issues_handled_by_session_relabel.add(w.issue_number)
                        elif active_labels and inspection.ahead_count > 0:
                            base_branch = None
                            if inspection.resolved_base_ref:
                                base_branch = resolve_base_branch_name(
                                    repo_root, inspection.resolved_base_ref
                                )
                            fix_actions = [
                                f"push branch '{w.branch}' to origin",
                                f"create PR for issue #{w.issue_number} from branch '{w.branch}'",
                            ]
                            add_labels = (labels_cfg.pr_open,)
                            for label in sorted(active_labels):
                                fix_actions.append(
                                    f"remove label '{label}' from issue #{w.issue_number}"
                                )
                            fix_actions.append(
                                f"add label '{labels_cfg.pr_open}' to issue #{w.issue_number}"
                            )
                            drift.append(
                                DriftItem(
                                    kind="session_unpublished_work_salvaged",
                                    issue_number=w.issue_number,
                                    pr_number=None,
                                    detail=(
                                        f"issue #{w.issue_number} session has a worktree "
                                        f"with {inspection.ahead_count} unpushed commit(s); "
                                        f"salvaging by pushing branch '{w.branch}' and opening a PR"
                                    ),
                                    fix_actions=tuple(fix_actions),
                                    remove_labels=tuple(sorted(active_labels)),
                                    add_labels=add_labels,
                                    branch=w.branch,
                                    base_branch=base_branch,
                                )
                            )
                            issues_handled_by_session_relabel.add(w.issue_number)
                        elif active_labels:
                            fix_actions = [
                                f"remove label '{label}' from issue #{w.issue_number}"
                                for label in sorted(active_labels)
                            ]
                            add_labels: tuple[str, ...] = ()
                            if labels_cfg.ready not in issue_labels:
                                fix_actions.append(
                                    f"add label '{labels_cfg.ready}' to issue #{w.issue_number}"
                                )
                                add_labels = (labels_cfg.ready,)

                            drift.append(
                                DriftItem(
                                    kind="session_failed_relabeled",
                                    issue_number=w.issue_number,
                                    pr_number=None,
                                    reason="dead_session_no_open_pr",
                                    failure_kind=failure_kind,
                                    detail=(
                                        f"issue #{w.issue_number} session died with "
                                        f"{failure_kind or 'unknown failure'}, no open PR, "
                                        f"reconciling labels from {sorted(active_labels)} to dispatchable"
                                    ),
                                    fix_actions=tuple(fix_actions),
                                    remove_labels=tuple(sorted(active_labels)),
                                    add_labels=add_labels,
                                )
                            )
                            issues_handled_by_session_relabel.add(w.issue_number)

    return now
