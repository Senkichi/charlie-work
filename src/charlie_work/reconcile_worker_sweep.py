"""The Worker-Sidecar sweep for ``reconcile.detect_drift``.

Extracted from ``reconcile.py`` during the issue #3343 rework: the per-Worker
loop (live-session tracking, launch-stall detection, confirmed-dead
classify-and-reap) carried the new ``host_effects`` gate, and repo policy
(file-size ratchet, ``tests/test_file_size_ratchet.py``) bars new product
code from landing in an over-cap monolith. ``detect_drift`` delegates the
whole ``repo_root`` sweep to :func:`sweep_worker_sessions` and keeps
ownership of everything around it.

Import direction: ``reconcile`` -> ``reconcile_worker_sweep`` only. Names
this module needs back from ``reconcile`` (``DriftItem``, ``_issue_state``)
are imported lazily inside the function body, mirroring
``reconcile_salvage.py``'s cycle-breaking convention. The ``.worker`` /
``.post_mortem`` imports are likewise lazy so a test patch on
``charlie_work.worker.*`` / ``charlie_work.post_mortem.*`` is still picked
up at call time, exactly as it was when this code lived in
``detect_drift``'s body.
"""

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
    """Sweep live Worker Sidecars for launch-stall and confirmed-dead drift.

    Records every live Worker's issue number into
    ``live_session_issue_numbers`` so the issue loop cannot false-positive on
    it (issue #214). When ``host_effects`` is True this also signals Worker
    processes and writes, stamps or unlinks Sidecars — the launch-stall kill
    and the confirmed-dead classify-and-reap — and appends the drift items
    only those blocks emit. When False (read-only and dry-run Reconcile,
    issue #3343) both blocks are skipped entirely: nothing is signalled,
    nothing on the host changes, and dead/launch-stalled Workers simply do
    not appear in the drift report.

    ``skip_dead_session_sweep`` (merge-lane-recovery §6-B) suppresses only
    the confirmed-dead block; see ``detect_drift``'s docstring for why the
    periodic in-loop caller passes it.

    Mutates ``drift`` and the three sets in place and returns the freshest
    ``now`` — the launch-stall probe rebinds it to the wall clock — so the
    caller's post-sweep computations see the same value this code would have
    left behind inline. ``sidecar_issue_numbers`` records every Sidecar the
    walk found, minus the ones this sweep reaped.
    """
    from .post_mortem import classify_and_record
    from .reconcile import DriftItem, _issue_state
    from .worker import (
        _log_is_stalled_at_shim,
        is_worker_confirmed_dead,
        iter_workers,
        real_activity_probe_for,
    )

    sessions_dir = resolved_layout(config, repo_root).sessions_dir
    # state_dir root (sibling of state.json) for api-budget ledger settlement
    # on reap (issue #480). Resolved through runtime_paths so an absolute
    # state_dir config is honored identically to state.json itself.
    state_dir_root = runtime_paths(repo_root, config.runtime.state_dir).root
    if sessions_dir.is_dir():
        for w in iter_workers(sessions_dir):
            sidecar_issue_numbers.add(w.issue_number)
            # Track live sessions to avoid false-positive drift detection (issue #214)
            if w.is_alive():
                live_session_issue_numbers.add(w.issue_number)

            # Issue #221: detect launch_stalled sessions (alive but hung at shim marker)
            # Issue #280: corroborate against real-session activity before killing.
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
                    # Session is alive but stalled at shim marker - classify as launch_stalled
                    profile = worker_fate.profile_for(w.adapter_kind)
                    if profile is not None and profile.record_failure is not None:
                        profile.record_failure(
                            sessions_dir,
                            w.issue_number,
                            fallback_kind="launch_stalled",
                            config=config,
                        )

                    # Kill the process tree to free the slot
                    if w.pid is not None:
                        kill_process_tree(w.pid, w.process_start_time)
                        logger.warning(
                            "reconcile_launch_stall_kill issue=%s pid=%s open_pr=%s",
                            w.issue_number,
                            w.pid,
                            w.issue_number in open_prs_by_issue,
                        )

                    # Reap the sidecar to prevent phantom sessions
                    w.reap_sidecar(
                        sessions_dir,
                        api_config=config.api_worker,
                        state_dir=state_dir_root,
                    )
                    sidecar_issue_numbers.discard(w.issue_number)

                    # Reconcile labels for launch_stalled sessions with no open PR
                    if w.issue_number not in open_prs_by_issue:
                        issue = issues_by_number.get(w.issue_number)
                        if issue:
                            issue_labels = label_names(issue)
                            active_labels = issue_labels & labels_cfg.active
                            # Only relabel to ready when the GitHub issue is still open;
                            # closed issues are finalized by state_active_status_issue_closed.
                            if active_labels and _issue_state(issue) == "OPEN":
                                # Remove all active labels and ensure ready label is present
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
                                # Mark this issue as handled to avoid double-emission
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
                # Issue #252: inspect the worktree before deciding how to classify.
                # This is the single enforcement point shared with workflow.py.
                worktree_path = Path(w.worktree_path)
                inspection = inspect_worktree_state(
                    worktree_path,
                    config.dispatch.base_ref,
                    config.dispatch.injected_paths,
                    config.dispatch.materialize_dirs,
                )
                is_completed = inspection.state == WorktreeState.COMPLETED
                profile = worker_fate.profile_for(w.adapter_kind)

                # Issue #261: post-mortem extraction is intertwined with log-tail
                # classification. For a completed-but-unpublished worktree, we want
                # failure_kind to be "unpublished_work" even if the terminal log
                # tail would otherwise look like a tool-rejection (worker_blocked).
                # Call update_* first when completed, then run classify_and_record
                # for diagnostics. For non-completed sessions, preserve the original
                # ordering so worker_blocked still escalates.
                if is_completed:
                    # session_completed=True (issue #656): the worktree
                    # inspection just above is ground truth this session
                    # produced real, committable work -- skip log-tail
                    # marker matching entirely rather than let it treat
                    # the session's own completion-summary prose as a
                    # provider-throttle signature. See sidecar_failure.record_sidecar_failure,
                    # reached through AdapterFateProfile.record_failure.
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
                    # Diagnostic post-mortem; its worker_blocked verdict is ignored
                    # because the worktree itself proves the work was completed.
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
                    # Issue #1917: persist the classification on the
                    # issue entry so workflow.py's state.json-keyed
                    # orphan sweep — which runs after the sidecar is
                    # reaped just below — can exempt provider-throttle
                    # deaths (is_provider_throttle_failure) from its
                    # dead_dispatched_reap_minutes escalation and the
                    # orphan-redispatch cap, matching the #1684
                    # exemption the rework lanes already apply.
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
                    # Update state with throttle window
                    # This is a no-op drift item that just signals state update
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

                # Reap the sidecar to prevent phantom sessions from PID recycling (issue #113)
                # Delete the sidecar file after the session is detected as dead and classified
                w.reap_sidecar(
                    sessions_dir,
                    api_config=config.api_worker,
                    state_dir=state_dir_root,
                )
                sidecar_issue_numbers.discard(w.issue_number)

                # Issue #118: reconcile labels for dead sessions with no open PR
                # A dead worker with no open PR is recoverable and should be relabeled
                # as dispatchable (remove active labels, ensure ready label present)
                # Only count OPEN PRs (not CLOSED/MERGED) for the guard
                if w.issue_number not in open_prs_by_issue:
                    issue = issues_by_number.get(w.issue_number)
                    # Only relabel salvage/escalate open issues. Closed issues with
                    # active state-machine status are finalized by state_active_status_issue_closed.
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
                                    # Issue #807: carry the failure_kind so
                                    # apply_fixes can derive reason_class
                                    # (judgment vs mechanical) instead of
                                    # hardcoding "mechanical" -- a
                                    # worktree_unsafe_local_commits death
                                    # is a judgment call and must land
                                    # human_needed, not operator_queue.
                                    failure_kind=failure_kind,
                                )
                            )
                            # Mark this issue as handled to avoid double-emission with
                            # issue_active_label_no_open_pr (both fire for dead-session-with-no-PR-ever)
                            issues_handled_by_session_relabel.add(w.issue_number)
                        elif active_labels and inspection.ahead_count > 0:
                            # Issue #252: completed-but-unpublished work takes the salvage
                            # path (push + PR) instead of re-dispatching.
                            # Issue #1130: relax from ``is_completed`` to
                            # ``ahead_count > 0`` — a worktree with
                            # committed-but-unpushed work plus shim/scaffolding
                            # dirt (not in ``injected_paths``) classifies as
                            # PARTIAL, not COMPLETED, but the committed work
                            # is still salvageable. Salvage pushes the branch
                            # ref (the committed work), not the working tree.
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
                            # Mark this issue as handled to avoid double-emission with
                            # issue_active_label_no_open_pr (both fire for dead-session-with-no-PR-ever)
                            issues_handled_by_session_relabel.add(w.issue_number)
                        elif active_labels:
                            # Remove all active labels and ensure ready label is present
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
                            # Mark this issue as handled to avoid double-emission with
                            # issue_active_label_no_open_pr (both fire for dead-session-with-no-PR-ever)
                            issues_handled_by_session_relabel.add(w.issue_number)

    return now
