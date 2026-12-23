from __future__ import annotations

from typing import Any
import json

from charlie_work.github import GitHubError
from charlie_work.labels import TransitionOutcome
from charlie_work.local_lane import LOCAL_PENDING_STATUS, is_local_pr_record
from charlie_work.local_work_park import _post_branch_comment
from charlie_work.review_decision import record_decision
from charlie_work.state import (
    PASSIVE_OPEN_STATUS,
    SINK_STATUSES,
)
from charlie_work.unescalate_reset_fields import (
    UNESCALATE_VERDICT_VOIDED_AT_KEY,
    stamp_unescalate_cleared_markers,
    stamp_unescalate_released_head,
)
from charlie_work.worktree import (
    OPERATOR_MARKER_KIND,
    OPERATOR_MARKER_SESSION_ID,
    WORKTREE_UNSAFE_KINDS,
)
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult


_PR_REENTRY_TARGETS = frozenset({PASSIVE_OPEN_STATUS, LOCAL_PENDING_STATUS, "approved"})


def claim(self, issue_number: int, release: bool = False) -> CommandResult:
    try:
        issue = self.gh.issue_view(issue_number)
    except GitHubError as exc:
        return CommandResult(
            False, f"issue #{issue_number} not found: {exc}", {"issue_number": issue_number}
        )

    branch_name = self._branch_name(issue)
    worktree_path = _wf.worktree_path_for_branch(
        self.repo_root, branch_name, self._layout.worktrees
    )

    marker_written = False
    if not release and worktree_path.is_dir():
        try:
            _wf.write_worktree_marker(
                worktree_path,
                0,
                OPERATOR_MARKER_SESSION_ID,
                kind=OPERATOR_MARKER_KIND,
            )
            marker_written = True
        except OSError:
            pass
    elif release:
        try:
            _wf.remove_worktree_marker(worktree_path, session_id=OPERATOR_MARKER_SESSION_ID)
        except OSError:
            pass

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        if release:
            state = _wf.release_operator_claimed(state, issue_number)
        else:
            state = _wf.set_operator_claimed(state, issue_number)
        state = self._record_event(
            state,
            "operator_claim_released" if release else "operator_claim",
            {
                "issue_number": issue_number,
                "branch_name": branch_name,
                "worktree_path": str(worktree_path),
                "marker_written": marker_written,
            },
        )
        _wf.save_state(self.paths.state_file, state)

    message = (
        f"operator claim released for issue #{issue_number}"
        if release
        else f"operator claim recorded for issue #{issue_number}"
    )
    return CommandResult(
        True,
        message,
        {
            "issue_number": issue_number,
            "branch_name": branch_name,
            "worktree_path": str(worktree_path),
            "released": release,
            "marker_written": marker_written,
        },
    )


def merge_authorize(
    self,
    pr_number: int,
    reason: str,
    *,
    by: str | None = None,
    sha: str | None = None,
) -> CommandResult:
    if not reason.strip():
        return CommandResult(
            False,
            "a non-empty --reason is required to record a merge authorization "
            "(a tripwire that can be silenced silently is no control)",
            {"pr": pr_number},
        )

    pr = self.gh.pr_view(pr_number)
    if not isinstance(pr, dict) or not pr:
        return CommandResult(
            False,
            f"PR #{pr_number}: cannot read PR from GitHub — refusing to authorize",
            {"pr": pr_number, "authorized": False, "reason": "pr_unreadable"},
        )

    authorized_sha = sha if sha is not None else pr.get("headRefOid")
    if not authorized_sha or not isinstance(authorized_sha, str):
        return CommandResult(
            False,
            f"PR #{pr_number}: no head SHA to bind the authorization to "
            "— refusing to record an unbound override",
            {"pr": pr_number, "authorized": False, "reason": "no_head_sha"},
        )

    decision_path = self.paths.prs / f"pr-{pr_number}" / "review-decision.json"
    override_payload = {
        "by": by,
        "reason": reason,
        "authorized_sha": authorized_sha,
        "authorized_at": _wf.utc_now(),
    }

    with _wf.state_lock(self.paths.state_file):
        if decision_path.exists():
            try:
                with decision_path.open("r", encoding="utf-8") as handle:
                    existing = json.load(handle)
                if not isinstance(existing, dict):
                    existing = {}
            except (OSError, json.JSONDecodeError):
                existing = {}
        else:
            existing = {}
        updated = {**existing, "authorized_override": override_payload}
        record_decision(decision_path.parent, updated, None, archive_round=False)
        state = _wf.load_state(self.paths.state_file)
        state = self._record_event(
            state,
            "merge_authorized",
            {
                "pr": pr_number,
                "by": by,
                "reason": reason,
                "authorized_sha": authorized_sha,
            },
        )
        _wf.save_state(self.paths.state_file, state)

    return CommandResult(
        True,
        f"PR #{pr_number}: recorded operator authorization to merge at head "
        f"{authorized_sha} (by {by or 'unknown'})",
        {
            "pr": pr_number,
            "authorized": True,
            "authorized_sha": authorized_sha,
            "authorized_by": by,
            "reason": reason,
            "decision_path": str(decision_path),
            "state_file": str(self.paths.state_file),
        },
    )


def unescalate(
    self,
    pr_number: int | None = None,
    issue_number: int | None = None,
    *,
    dry_run: bool = False,
    requeue: bool = False,
) -> CommandResult:
    if pr_number is None and issue_number is None:
        return CommandResult(False, "unescalate requires --pr and/or --issue", {})

    state = _wf.load_state_locked(self.paths.state_file)

    if pr_number is None and issue_number is not None:
        open_pr_numbers = sorted(
            int(k)
            for k, v in state.get("prs", {}).items()
            if isinstance(v, dict)
            and v.get("issue_number") == issue_number
            and v.get("status") not in ("merged", "closed")
            and k.isdigit()
        )
        if open_pr_numbers:
            pr_number = open_pr_numbers[0]
    pr_state = state.get("prs", {}).get(str(pr_number), {}) if pr_number is not None else {}
    if issue_number is None and pr_number is not None:
        issue_number = pr_state.get("issue_number")
    issue_state = (
        state.get("issues", {}).get(str(issue_number), {}) if issue_number is not None else {}
    )

    pr_status = pr_state.get("status")
    pr_stuck = pr_status in SINK_STATUSES or pr_status == "janitor_blocked"
    issue_stuck = issue_state.get("status") in SINK_STATUSES
    mention_flagged = (
        isinstance(issue_state, dict)
        and bool(issue_state.get("merged_pr_mention_flagged_at"))
        and not issue_state.get("mention_rearmed_at")
    )
    if not pr_stuck and not issue_stuck and not mention_flagged:
        return CommandResult(
            True,
            f"nothing to unescalate (pr={pr_number} status="
            f"{pr_state.get('status')!r}, issue={issue_number} status="
            f"{issue_state.get('status')!r}, mention_flagged={mention_flagged})",
            {"pr": pr_number, "issue": issue_number, "changed": False},
        )

    live_pr = self.gh.pr_view(pr_number) if pr_number is not None else {}
    live_pr_state = str((live_pr or {}).get("state") or "").upper()

    if issue_number is not None:
        from charlie_work.worker import issue_worker_liveness

        sessions_dir = self._layout.sessions_dir
        verdict = issue_worker_liveness(
            issue_number, issue_state, sessions_dir, self.config, self.host.clock.now()
        )
    else:
        verdict = None
    if verdict is not None and verdict.live:
        return CommandResult(
            True,
            f"issue #{issue_number} has a live worker session; nothing to "
            f"unescalate (pr={pr_number} left untouched) -- {verdict.reason}",
            {
                "pr": pr_number,
                "issue": issue_number,
                "issue_worker_alive": True,
                "issue_worker_last_activity_at": verdict.last_activity_at,
                "issue_worker_last_activity_source": verdict.last_activity_source,
                "issue_worker_session_started_at": verdict.session_started_at,
                "issue_worker_pid": verdict.pid,
                "issue_worker_source": verdict.source,
                "changed": False,
            },
        )

    if (
        issue_number is not None
        and issue_stuck
        and issue_state.get("escalation_reason") in WORKTREE_UNSAFE_KINDS
    ):
        unsafe_reason = self._worktree_still_unsafe(issue_number, state, dry_run=dry_run)
        if unsafe_reason:
            return CommandResult(
                True,
                f"issue #{issue_number} escalated as worktree_unsafe; "
                f"worktree is still unsafe ({unsafe_reason}) — clearing "
                f"the label would change nothing causal. Remove or "
                f"commit the worktree work before re-arming.",
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "worktree_still_unsafe": True,
                    "worktree_unsafe_reason": unsafe_reason,
                    "changed": False,
                },
            )

    transitions: dict[str, list[Any]] = {}
    label_edge: str | None = None
    parked_branch: str | None = None

    issue_status_action: str = "leave"
    if issue_number is not None:
        if live_pr_state == "OPEN" and pr_number is not None:
            issue_status_action = "passive"
            label_edge = "unescalated_pr_open"
        elif live_pr_state in ("MERGED", "CLOSED"):
            if (issue_stuck or mention_flagged) and not _wf._has_other_open_pr(
                state, issue_number, pr_number
            ):
                issue_status_action = "drop"
                label_edge = "unescalated_requeued"
            else:
                label_edge = None
        elif issue_stuck or mention_flagged:
            issue_status_action = "drop"
            label_edge = "unescalated_requeued"
            if not requeue:
                parked_branch = self._local_finished_branch(issue_number, issue_state, pr_state)
                if parked_branch is not None:
                    issue_status_action = "passive"
                    label_edge = "local_work_ready"

    pr_status_target: str | None = None
    if pr_number is not None and pr_stuck:
        if live_pr_state == "MERGED":
            pr_status_target = "merged"
        elif live_pr_state == "CLOSED":
            pr_status_target = "closed"
        else:
            pr_status_target = PASSIVE_OPEN_STATUS

    local_lane_record = is_local_pr_record(pr_state)
    local_still_valid: tuple[dict[str, Any], str] | None = None
    local_record_head: str | None = None
    if parked_branch is not None and local_lane_record:
        (
            pr_status_target,
            local_still_valid,
            local_record_head,
        ) = self._local_park_reentry_target(
            pr_number,
            pr_state,
            pr_stuck=pr_stuck,
            pr_status_target=pr_status_target,
        )

    still_valid_verdict = (
        local_still_valid
        if pr_status_target == LOCAL_PENDING_STATUS
        else self._still_valid_recorded_verdict(pr_number, live_pr.get("headRefOid"))
        if pr_status_target == PASSIVE_OPEN_STATUS and not local_lane_record
        else None
    )
    if still_valid_verdict is not None and still_valid_verdict[0].get("decision") == "approved":
        still_valid_verdict = None

    def _apply_pr_reset(entry: dict[str, Any]) -> dict[str, Any]:
        updated = dict(entry)
        updated["status"] = pr_status_target
        if pr_status_target in _PR_REENTRY_TARGETS:
            updated["review_dispatch_attempt_count"] = 0
            updated["request_changes_count"] = 0
            for field_name in self._UNESCALATE_PR_RESET_FIELDS:
                if field_name in ("review_dispatch_attempt_count", "request_changes_count"):
                    continue
                updated.pop(field_name, None)
            if parked_branch is not None and is_local_pr_record(updated):
                updated["branch"] = parked_branch
                updated["headRefName"] = parked_branch
        elif pr_status_target == "merged":
            if entry.get("status") != "merged":
                updated["merged_at"] = _wf.utc_now()
        return updated

    def _apply_issue_reset(entry: dict[str, Any]) -> dict[str, Any]:
        updated = dict(entry)
        if issue_status_action == "passive":
            updated["status"] = PASSIVE_OPEN_STATUS
        elif issue_status_action == "drop":
            updated.pop("status", None)
        for field_name in self._UNESCALATE_ISSUE_RESET_FIELDS:
            updated.pop(field_name, None)
        stamp_unescalate_cleared_markers(updated, entry, now=_wf.utc_now())
        return updated

    if pr_number is not None and pr_status_target is not None:
        snapshot_new_pr = _apply_pr_reset(pr_state)
        if snapshot_new_pr.get("status") != pr_state.get("status"):
            transitions["pr.status"] = [pr_state.get("status"), snapshot_new_pr["status"]]
    if still_valid_verdict is not None:
        transitions["pr.review_decision"] = [still_valid_verdict[0].get("decision"), "pending"]
    if issue_number is not None:
        snapshot_new_issue = _apply_issue_reset(issue_state)
        if snapshot_new_issue.get("status") != issue_state.get("status"):
            transitions["issue.status"] = [
                issue_state.get("status"),
                snapshot_new_issue.get("status"),
            ]

    prior_blocked_environment_count = (
        len(
            _wf._windowed_blocked_environment_at(
                issue_state,
                window_minutes=self.config.watchdog.redispatch_window_minutes,
            )
        )
        if isinstance(issue_state, dict)
        else 0
    )

    if dry_run:
        return CommandResult(
            True,
            f"dry-run: would unescalate pr={pr_number} issue={issue_number} "
            f"(label edge: {label_edge})",
            {
                "pr": pr_number,
                "issue": issue_number,
                "transitions": transitions,
                "label_edge": label_edge,
                "parked_branch": parked_branch,
                "mention_rearmed": mention_flagged,
                "blocked_environment_at_reset": prior_blocked_environment_count > 0,
                "blocked_environment_at_prior_count": prior_blocked_environment_count,
                "verdict_would_be_voided": still_valid_verdict is not None,
                "changed": False,
            },
        )

    verdict_voided = False
    mention_rearmed = False
    cleared_escalation_reason: str | None = None
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        if pr_number is not None:
            fresh_pr = state["prs"].get(str(pr_number))
            released_head = (
                (local_record_head if local_lane_record else live_pr.get("headRefOid"))
                if pr_status_target in _PR_REENTRY_TARGETS
                and "review_blocked"
                in (issue_state.get("escalation_reason"), pr_state.get("escalation_reason"))
                else None
            )
            if pr_status_target is not None:
                state["prs"][str(pr_number)] = {
                    **stamp_unescalate_released_head(
                        _apply_pr_reset(fresh_pr if isinstance(fresh_pr, dict) else {}),
                        released_head,
                    ),
                    "number": pr_number,
                }
            elif isinstance(fresh_pr, dict):
                stamp_unescalate_released_head(fresh_pr, released_head)
        if still_valid_verdict is not None:
            voided_decision, _reason = still_valid_verdict
            live_decision = self._review_decision(pr_number)
            if live_decision.get("decision") == voided_decision.get(
                "decision"
            ) and live_decision.get("reviewed_head_sha") == voided_decision.get(
                "reviewed_head_sha"
            ):
                pr_dir = self.paths.prs / f"pr-{pr_number}"
                record_decision(
                    pr_dir,
                    {
                        **voided_decision,
                        "verdict_provenance": voided_decision.get("verdict_provenance"),
                    },
                    None,
                    archive_round=True,
                )
                record_decision(
                    pr_dir,
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "decision": "pending",
                        "summary": "",
                        "required_changes": [],
                        "reviewed_at": None,
                        "verdict_provenance": None,
                    },
                    local_record_head if local_lane_record else live_pr.get("headRefOid"),
                    archive_round=False,
                )
                verdict_voided = True
                pr_record = state["prs"].get(str(pr_number))
                if isinstance(pr_record, dict):
                    pr_record[UNESCALATE_VERDICT_VOIDED_AT_KEY] = _wf.utc_now()
        if issue_number is not None:
            fresh_issue = state["issues"].get(str(issue_number), {})
            if isinstance(fresh_issue, dict):
                cleared_escalation_reason = fresh_issue.get("escalation_reason")
            state["issues"][str(issue_number)] = {
                **_apply_issue_reset(fresh_issue if isinstance(fresh_issue, dict) else {}),
                "number": issue_number,
            }
            fresh_mention_flagged = (
                isinstance(fresh_issue, dict)
                and bool(fresh_issue.get("merged_pr_mention_flagged_at"))
                and not fresh_issue.get("mention_rearmed_at")
            )
            if fresh_mention_flagged:
                state = self._stamp_mention_rearm(state, [issue_number])
                mention_rearmed = True
        state = self._record_event(
            state,
            "unescalate",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "transitions": transitions,
                "label_edge": label_edge,
                "parked_branch": parked_branch,
                "mention_rearmed": mention_rearmed,
                "blocked_environment_at_reset": prior_blocked_environment_count > 0,
                "blocked_environment_at_prior_count": prior_blocked_environment_count,
                "verdict_voided": verdict_voided,
                "cleared_escalation_reason": cleared_escalation_reason,
            },
        )
        _wf.save_state(self.paths.state_file, state)

    label_error = None
    if label_edge is not None and issue_number is not None:
        result = _wf.transition(
            self.gh,
            self.config.labels,
            int(issue_number),
            label_edge,
            state_path=self.paths.state_file,
            repo=self.repo_root.name,
        )
        if result.outcome != TransitionOutcome.APPLIED:
            label_error = {
                "edge": label_edge,
                "outcome": result.outcome.value,
                "add_failures": result.add_failures,
                "remove_failures": result.remove_failures,
            }
            with _wf.state_lock(self.paths.state_file):
                state = _wf.load_state(self.paths.state_file)
                entry = state["issues"].get(str(issue_number), {})
                state["issues"][str(issue_number)] = {
                    **(entry if isinstance(entry, dict) else {}),
                    "number": issue_number,
                    "label_error": label_error,
                }
                _wf.save_state(self.paths.state_file, state)
        elif parked_branch is not None:
            _post_branch_comment(
                self.gh, self.config, self.repo_root, parked_branch, int(issue_number)
            )

    summary = ", ".join(f"{k}: {old!r} -> {new!r}" for k, (old, new) in transitions.items())
    message = f"unescalated pr={pr_number} issue={issue_number}"
    if summary:
        message += f" ({summary})"
    if mention_rearmed:
        message += " (mention flag re-armed)"
    if parked_branch is not None:
        message += f" (parked branch {parked_branch} for the local path)"
    if label_error:
        message += f" (label update failed: {label_error['outcome']})"
    return CommandResult(
        True,
        message,
        {
            "pr": pr_number,
            "issue": issue_number,
            "transitions": transitions,
            "label_edge": label_edge,
            "parked_branch": parked_branch,
            "label_error": label_error,
            "mention_rearmed": mention_rearmed,
            "verdict_voided": verdict_voided,
            "cleared_escalation_reason": cleared_escalation_reason,
            "changed": True,
        },
    )


def ack_unauthorized_merge(
    self, pr_number: int, reason: str, *, by: str | None = None
) -> CommandResult:
    if not reason.strip():
        return CommandResult(
            False,
            "a non-empty --reason is required to acknowledge an unauthorized-merge "
            "finding (a tripwire that can be silenced silently is no control)",
            {"pr": pr_number},
        )

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        acks = state.get(_wf.UNAUTHORIZED_MERGE_ACK_KEY)
        if not isinstance(acks, dict):
            acks = {}
        acks[str(pr_number)] = {
            "acknowledged_at": _wf.utc_now(),
            "reason": reason,
            "by": by,
        }
        state[_wf.UNAUTHORIZED_MERGE_ACK_KEY] = acks
        detected = state.get(_wf.UNAUTHORIZED_MERGE_DETECTED_KEY)
        if isinstance(detected, dict) and str(pr_number) in detected:
            state[_wf.UNAUTHORIZED_MERGE_DETECTED_KEY] = {
                key: value for key, value in detected.items() if key != str(pr_number)
            }
        state = self._record_event(
            state,
            "unauthorized_merge_acknowledged",
            {"pr": pr_number, "reason": reason, "by": by},
        )
        _wf.save_state(self.paths.state_file, state)

    return CommandResult(
        True,
        f"acknowledged unauthorized-merge finding for PR #{pr_number} "
        f"in {self.paths.state_file}; it will no longer pin ok=False",
        {
            "pr": pr_number,
            "reason": reason,
            "by": by,
            "state_file": str(self.paths.state_file),
        },
    )
