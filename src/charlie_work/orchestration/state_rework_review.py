"""Rework-to-review routing and stranded-commit salvage delegates for ``OrchestratorApp``.

Track 2 Phase B leaf L01 batch 2 (issue #1645, parent #1632, umbrella #1582).
Method bodies moved verbatim from ``OrchestratorApp`` in ``charlie_work.workflow``;
the ``workflow_delegation`` installer re-attaches each ``def`` onto the class.
"""

from __future__ import annotations

from typing import Any

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work import rework_outcome as _rework_outcome


def _route_rework_candidate_to_review(
    self,
    issue_number: int,
    pr_number: int,
    reviewed_head_sha_before: str | None,
) -> tuple[bool, CommandResult]:
    """Route a rework_requested issue back to the review lane instead of
    relaunching a worker onto a PR whose rework output is already live
    (issue #339): either the PR head moved past the last request_changes
    verdict or a body-only rework changed the description without moving
    the head, so a relaunch would find nothing to do, idle, and get
    watchdog-reaped.

    Reuses ``review()`` — the review lane's own packet-regeneration entry
    point — instead of duplicating its janitor/test-adequacy gating and
    label-transition logic here.

    Returns a ``(routed, review_result)`` pair. ``routed`` is True only
    when ``review()`` actually produced a fresh, undecided packet against
    the new head. ``review()`` has its own early-returns that leave
    GitHub/labels untouched — most notably the deterministic janitor gate
    (conflicting/draft/red-CI), which returns ``ok=False`` *before*
    writing any packet or firing the ``review_started`` transition, and
    without touching ``reviewed_head_sha``. Flipping the issue's status
    to "reviewing" in that case would desync state.json from GitHub
    reality (labels still say needs-rework, no packet exists) with no
    automated recovery path, since the issue would silently drop out of
    dispatch_rework's own candidate pool forever (issue #339 finding 1).
    So the status flip additionally requires ``review_result.ok`` on top
    of the pre-existing "no fresh decision recorded" check: ``review()``
    can itself invoke ``record_review`` (the test-adequacy hard gate
    re-failing on the new head), which already reconciles the issue's
    status and ``reviewed_head_sha`` — that path returns ``ok=True`` but
    must not be re-flipped here either, so both checks are required.
    ``review()``'s other ``ok=True`` no-packet returns —
    ``routed_to_rework``, ``closed_unmerged_converged``, and the #2051
    ``escalation_deferred_live_worker`` deferral — are each excluded
    from the flip individually below.

    When ``routed`` is False, the issue's status is left untouched
    (``rework_requested``), so the next dispatch_rework pass naturally
    retries — the block is often transient (e.g. a merge-train branch
    sync resolving a conflict).
    """
    # Issue #1853: a credential-free rework worker cannot run ``gh`` itself,
    # so any PR body/comment update it wants is drafted in
    # ``.worker-outcome.json``. Apply it here -- after the upstream routing
    # checks already proved the worker's output is live, and before review()
    # regenerates the packet -- so the packet sees the post-edit PR state
    # and a janitor-blocked (retried) route still lands the edits. The
    # helper verifies the reported head against the live remote head and
    # dedups per head, so a retried pass never double-posts.
    _rework_outcome.apply_rework_worker_outcome(
        self.gh,
        repo_root=self.repo_root,
        worktrees_dir=self._layout.worktrees,
        sessions_dir=self._layout.sessions_dir,
        state_file=self.paths.state_file,
        write_gate=self.write_gate,
        issue_number=issue_number,
        pr_number=pr_number,
    )
    review_result = self.review(pr_number)
    routed = False
    # review() can now return ok=True for a reason OTHER than "a fresh
    # review packet was produced": the janitor-gate conflict/no-op-rework
    # routing (_route_janitor_gate_failure_to_rework) also returns ok=True
    # when it re-requests rework, with no packet and no review_started
    # transition. That outcome must be treated the same as "review()
    # blocked" here -- the issue stays rework_requested for the next
    # dispatch_rework pass, not flipped to "reviewing" -- otherwise this
    # would desync state.json from GitHub reality exactly the way the
    # ok=False janitor-block case already guards against (issue #339
    # finding 1, see this method's docstring).
    routed_to_rework = bool(review_result.data.get("routed_to_rework"))
    # Issue #558: review() also returns ok=True when it converges a
    # CLOSED-unmerged PR's state entry to "closed" at the janitor gate.
    # The PR is dead, not a fresh-packet candidate, so flipping the issue
    # to "reviewing" here would strand it in an ACTIVE_STATE_STATUS no
    # reconcile rule clears while the GitHub issue stays open (the closed
    # PR still links to the issue, so issue_active_label_no_open_pr does
    # not fire; "reviewing" is a VALID_ISSUE_STATUSES member, so the
    # unknown-status recompute sweep skips it). The issue stays
    # rework_requested and the existing closed-unmerged issue-side
    # handling (closed_unmerged_pr_active_labels) finalizes it.
    closed_unmerged_converged = bool(review_result.data.get("closed_unmerged_converged"))
    # Issue #2051: the janitor cap router returns ok=True with
    # ``escalation_deferred_live_worker`` when it DEFERRED the cap
    # escalation because a live worker still holds the issue. That
    # outcome is neither a fresh packet nor a routing -- the live worker
    # may still be committing to the PR -- so it must not flip the issue
    # to "reviewing" either. The marker/event were already recorded
    # inside review(); the issue stays rework_requested and the cap is
    # re-evaluated next pass.
    escalation_deferred_live_worker = bool(
        review_result.data.get("escalation_deferred_live_worker")
    )
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        pr_state = state["prs"].get(str(pr_number), {})
        entry = state["issues"].get(str(issue_number), {})
        decision_unchanged = pr_state.get("reviewed_head_sha") == reviewed_head_sha_before
        if (
            review_result.ok
            and not routed_to_rework
            and not closed_unmerged_converged
            and not escalation_deferred_live_worker
            and decision_unchanged
            and isinstance(entry, dict)
            and entry.get("status") == "rework_requested"
        ):
            state["issues"][str(issue_number)] = {**entry, "status": "reviewing"}
            routed = True
        state = _wf.append_event(
            state,
            "rework_already_pushed",
            {
                "issue_number": issue_number,
                "pr_number": pr_number,
                "review_ok": review_result.ok,
                "routed": routed,
            },
            state_path=self.paths.state_file,
        )
        _wf.save_state(self.paths.state_file, state)
    return routed, review_result


def _salvage_rework_stranded_commits(
    self,
    issue_number: int,
    pr_data: dict[str, Any],
    issue_entry: dict[str, Any],
) -> bool:
    """Salvage-push stranded commits from a dead rework worker's worktree
    before the death-loop escalation gate fires (issue #1239).

    Returns ``True`` when the push succeeded (stranded commits were
    published); ``False`` for any non-push outcome (no stranded commits,
    divergence, remote-head-not-local, missing worktree/branch, or git
    error).  The caller treats a ``True`` result as "the death produced
    completed work — do NOT count it toward ``worker_death_loop``" and
    routes the issue to review instead of escalating.

    Reuses ``salvage_push_stranded_commits`` — the same sanctioned-git
    primitive the fresh-dispatch salvage lane uses (#1248): ls-remote
    before pushing (never trust the sidecar's ``push_succeeded``), never
    force-push, fast-forward only.  Records a state event so the salvage
    is observable even when the death-loop gate would have escalated.
    """
    live_head = pr_data.get("headRefOid")
    if not live_head:
        return False
    branch = issue_entry.get("branch_name") if isinstance(issue_entry, dict) else None
    if not branch:
        return False
    # Issue #1239 round-3: ``issue_entry`` comes from the
    # ``head_check_state`` snapshot loaded at the top of
    # ``dispatch_rework``'s candidate loop.  Between that snapshot and
    # this call the issue's status may have already moved off
    # ``rework_requested`` (e.g. a concurrent loop pass dispatched it,
    # escalated it, or the issue was closed).  Re-check under the state
    # lock BEFORE any network push — a salvage push to the shared origin
    # remote for an issue that is no longer rework_requested would be an
    # unaudited side effect with no event trail if it succeeded.  Mirrors
    # the precondition added to ``_reap_restore_rework_requested`` (which
    # checks ``status == "dispatched"`` because that lane handles
    # already-dispatched workers); this lane's eligible state is
    # ``rework_requested`` because ``dispatch_rework`` only selects
    # candidates with that status.  The network git push below stays
    # outside any lock; the event-recording state_lock scope further down
    # is still load-bearing (status can move again between this check and
    # that scope).
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        fresh_entry = state["issues"].get(str(issue_number), {})
        if not isinstance(fresh_entry, dict) or fresh_entry.get("status") != "rework_requested":
            return False
    wt_path = _wf.worktree_path_for_branch(self.repo_root, branch, self._layout.worktrees)
    result = _wf.salvage_push_stranded_commits(
        self.repo_root,
        branch,
        wt_path,
        base_ref=self.config.dispatch.base_ref,
        dry_run=self.write_gate.dry_run,
    )
    if not result.pushed:
        return False
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        state = self.write_gate.append_event(
            state,
            "rework_stranded_commits_salvaged",
            {
                "issue_number": issue_number,
                "previous_status": "rework_requested",
                "new_status": "rework_requested",
                "reason": "death_loop_salvaged",
                "commit_count": result.commit_count,
                "old_remote_sha": result.old_remote_sha,
                "new_remote_sha": result.new_remote_sha,
            },
        )
        self.write_gate.save_state(state)
    return True


def _handle_stranded_closed_issue(
    self,
    pr: dict[str, Any],
    issue_number: int,
    issue: dict[str, Any],
) -> None:
    """Converge a stranded ``request_changes`` repair whose linked issue is
    CLOSED on GitHub (issue #1123, extracted from ``state_rework_routing``
    for the #2226 file-size ratchet).

    Records the ``stranded_skip_closed`` marker and normalizes the status
    to ``"closed"`` under the state lock so the next restorer pass
    short-circuits without a second ``gh.issue_view()`` call or a
    duplicate event, then strips active labels -- mirroring reconcile's
    ``state_active_status_issue_closed``, which cannot fire here because
    it requires a status in ``ACTIVE_STATE_STATUSES``. The label strip
    goes through ``self.write_gate.apply_issue_labels`` so the ``closed``
    disposition lands in this repo's events.db with ``repo`` bound (issue
    #2226); the remove set stays surgical (only the active labels
    actually present).
    """
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        issues = state.setdefault("issues", {})
        issue_entry = issues.get(str(issue_number), {})
        issue_entry["stranded_skip_closed"] = True
        if issue_entry.get("status") != "closed":
            issue_entry["status"] = "closed"
        issues[str(issue_number)] = issue_entry
        state = self._record_event(
            state,
            "stranded_request_changes_skipped_issue_closed",
            {
                "pr_number": int(pr["number"]),
                "issue_number": issue_number,
                "head_sha": pr.get("headRefOid"),
            },
        )
        # Issue #2226: kept ``write_gate.save_state`` — the label strip
        # below routes through the same gate, so a raw ``save_state``
        # inside this function would trip the exclusive-use predicate
        # (and split the dry-run contract: gated labels + raw state
        # write). Disclosed per review feedback on the original swap.
        self.write_gate.save_state(state)
    self.write_gate.apply_issue_labels(
        self.gh,
        self.config.labels,
        issue_number,
        remove=sorted(_wf.label_names(issue) & self.config.labels.active),
        to_state="closed",
        pr_number=int(pr["number"]),
        cause="closed_unmerged",
    )
