from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path
from typing import Any, Sequence

import charlie_work.superseded_worker_reap as superseded_worker_reap
import charlie_work.verdict_recording as verdict_recording
import charlie_work.verdict_rules as verdict_rules
import charlie_work.workflow as _wf
from charlie_work import review_interdiff as _review_interdiff
from charlie_work.command_result import CommandResult
from charlie_work.worker_pid_stamp import stamp_worker_process
from charlie_work.adapters import SessionRequest
import charlie_work.fleet_provider_throttle as fleet_provider_throttle
from charlie_work import role_selection
from charlie_work.fleet_registry import try_acquire_fleet_lock
from charlie_work.worker_launch_gate import (
    REASON_CONCURRENCY_CAP,
    WorkerLaunchDeferral,
    WorkerLaunchPermit,
    _launch_workers,
    issue_worker_launch_permit,
)
from charlie_work.github import GitHubError, label_names
from charlie_work.review_fleet_gate import (
    fleet_review_lock,
    fleet_review_lock_deferral,
    read_fleet_review_cap,
)
from charlie_work.janitor import check_operator_containment, check_test_adequacy
from charlie_work.local_approval_carry import approval_survives_head_move
from charlie_work.local_gate.model import PASSED_KEYS
from charlie_work.local_lane import (
    LOCAL_PENDING_STATUS,
    branch_diff,
    branch_head_sha,
    is_local_pr_record,
    local_base_branch,
    local_pr_dict,
    local_pr_records,
)
from charlie_work.local_work_park import publishes_pull_requests
from charlie_work.prompts import prompt_template_digest
from charlie_work.review_claim import ClaimPolicy, PacketBuilt, cap_reached, claimable, step
from charlie_work.review_claim.apply import (
    DispatchDifferences,
    DispatchEventShape,
    QuotaConsequence,
    ReviewSubject,
    run_reviewer_dispatch,
)
from charlie_work.review_decision import record_decision
from charlie_work.review_series_context import (
    build_series_context,
    issue_may_be_series,
    render_production_caller_rule,
    render_series_units_section,
)
from charlie_work.worker import iter_workers
from charlie_work.worktree import list_worktrees

_LIVE_DISPATCH_STATUSES = frozenset({"dispatched", "dispatch_pending", "manifest_written"})

_LOCAL_DIFFERENCES = verdict_recording.VerdictDifferences(
    wording=verdict_recording.VerdictWording(
        invalid_decision="invalid decision: {decision}",
        invalid_provenance="invalid verdict provenance: {provenance}",
        head_noun="branch",
        reviewed_head_flag="reviewed-head",
        choose_head_hint="pass reviewed_head to choose",
    ),
    stringify_required_changes=True,
    local_decision_fields=True,
)


def _local_lane(self, *, now: Any = None, limit: int | None = None) -> CommandResult:
    if publishes_pull_requests(self.gh):
        return CommandResult(
            True,
            "backend publishes pull requests; local lane not applicable",
            {"local": False},
        )
    if self.dry_run:
        return CommandResult(True, "dry run", {"local": True, "dry_run": True})
    resolved_now = now
    self._local_kill_switch_stall_alarm(now=resolved_now)
    packets = self._local_review_packets()
    dispatched: dict[str, Any] = {"launched": [], "claimed": []}
    if self.config.review_dispatch.enabled:
        dispatched = self._local_dispatch_reviewers(now=resolved_now)
    merges: list[dict[str, Any]] = []
    if self.config.auto_merge.enabled:
        merges = self._local_merge_approved()
    launches_suspended = limit is not None and limit <= 0
    rework = (
        {"dispatched": [], "failed": [], "skipped": []}
        if launches_suspended
        else self._local_dispatch_rework()
    )
    return CommandResult(
        True,
        "local lane pass complete",
        {
            "local": True,
            "adopted": packets["adopted"],
            "packets": packets["packets"],
            "reviewers_launched": dispatched.get("launched", []),
            "merges": merges,
            "rework_dispatched": rework.get("dispatched", []),
            "rework_launches_suspended": launches_suspended,
        },
    )


def _local_branch_for_issue(self, issue_number: int, issue_entry: dict[str, Any]) -> str | None:
    recorded = issue_entry.get("branch_name")
    if isinstance(recorded, str) and recorded:
        return recorded
    prefix = self.config.dispatch.branch_prefix
    want_prefix = f"refs/heads/{prefix}-{issue_number}"
    for entry in list_worktrees(self.repo_root):
        branch = str(entry.get("branch") or "")
        if branch == want_prefix or branch.startswith(f"{want_prefix}-"):
            return branch.removeprefix("refs/heads/")
    return None


def _local_review_packets(self) -> dict[str, Any]:
    results: dict[str, Any] = {"adopted": [], "packets": [], "skipped": []}
    labels = self.config.labels

    parked = self.gh.issue_list(labels=[labels.review_ready], state="open")
    state = _wf.load_state_locked(self.paths.state_file)
    base_branch = local_base_branch(self.repo_root)

    adopt: list[tuple[int, str, str]] = []
    for issue in parked:
        issue_number = int(issue["number"])
        existing = (state.get("prs") or {}).get(str(issue_number))
        if existing is not None:
            if not is_local_pr_record(existing):
                results["skipped"].append(
                    {"issue": issue_number, "reason": "non_local_record_exists"}
                )
            continue
        issue_entry = (state.get("issues") or {}).get(str(issue_number), {})
        branch = self._local_branch_for_issue(issue_number, issue_entry)
        head = branch_head_sha(self.repo_root, branch) if branch else None
        if not branch or head is None:
            with _wf.state_lock(self.paths.state_file):
                locked = _wf.load_state(self.paths.state_file)
                locked = self._record_event(
                    locked,
                    "local_review_adopt_failed",
                    {
                        "issue_number": issue_number,
                        "branch": branch,
                        "reason": "no_committed_branch",
                    },
                    level="warning",
                )
                self.write_gate.save_state(locked)
            results["skipped"].append({"issue": issue_number, "reason": "no_committed_branch"})
            continue
        adopt.append((issue_number, branch, head))
        results["adopted"].append({"issue": issue_number, "branch": branch, "head": head})

    if adopt:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            for issue_number, branch, head in adopt:
                pr_key = str(issue_number)
                prior = (state.get("prs") or {}).get(pr_key) or {}
                if prior and not is_local_pr_record(prior):
                    continue
                state["prs"][pr_key] = {
                    **prior,
                    "number": issue_number,
                    "local": True,
                    "issue_number": issue_number,
                    "branch": branch,
                    "headRefName": branch,
                    "headRefOid": head,
                    "baseRefName": base_branch or "HEAD",
                    "title": (state.get("issues") or {}).get(pr_key, {}).get("title"),
                    "status": LOCAL_PENDING_STATUS,
                }
                state = self._record_event(
                    state,
                    "local_review_adopted",
                    {
                        "issue_number": issue_number,
                        "pr_number": issue_number,
                        "branch": branch,
                        "head_sha": head,
                    },
                )
            self.write_gate.save_state(state)

    state = _wf.load_state_locked(self.paths.state_file)
    live_sidecar_issues = {
        w.issue_number for w in iter_workers(self._layout.sessions_dir) if w.is_alive()
    }
    for pr_key, record in sorted(local_pr_records(state).items(), key=lambda kv: int(kv[0])):
        pr_number = int(pr_key)
        status = record.get("status")
        if status in ("merged", "closed", "escalated", "blocked"):
            continue
        issue_number = int(record.get("issue_number") or pr_number)
        issue_entry = (state.get("issues") or {}).get(str(issue_number), {})
        branch = str(record.get("branch") or record.get("headRefName") or "")
        head = branch_head_sha(self.repo_root, branch) if branch else None
        if head is None:
            if (
                status == "approved"
                and self.config.auto_merge.enabled
                and all(record.get(field) for field in PASSED_KEYS)
            ):
                results["skipped"].append(
                    {"issue": issue_number, "reason": "local_merge_gate_branch_missing"}
                )
                continue
            with _wf.state_lock(self.paths.state_file):
                locked = _wf.load_state(self.paths.state_file)
                status = "escalated"
                locked["prs"][pr_key] = {
                    **(locked["prs"].get(pr_key) or {}),
                    "status": status,
                    "escalation_reason": "local_branch_missing",
                }
                locked = _wf._escalate_issue(
                    locked,
                    issue_number,
                    reason="local_branch_missing",
                    reason_class="mechanical",
                )
                locked = self._record_event(
                    locked,
                    "local_review_packet_failed",
                    {
                        "issue_number": issue_number,
                        "pr_number": pr_number,
                        "branch": branch,
                        "reason": "local_branch_missing",
                    },
                    level="warning",
                )
                self.write_gate.save_state(locked)
            self.write_gate.transition(
                self.gh, labels, issue_number, _wf._escalation_edge("escalated", "mechanical")
            )
            results["skipped"].append({"issue": issue_number, "reason": "local_branch_missing"})
            continue

        packet_head = self._read_packet_head_oid(pr_number)
        pr_dir = self.paths.prs / f"pr-{pr_number}"
        prompt_path = pr_dir / "review-prompt.md"
        template_sha = prompt_template_digest("review_local.md", self.prompt_dirs)
        packet_meta: dict[str, Any] = {}
        try:
            raw_meta = json.loads((pr_dir / "pr.json").read_text(encoding="utf-8"))
            if isinstance(raw_meta, dict):
                packet_meta = raw_meta
        except (OSError, json.JSONDecodeError):
            pass
        issue_status = issue_entry.get("status")
        issue_live = issue_status == "dispatch_pending" or (
            issue_status in _LIVE_DISPATCH_STATUSES and issue_number in live_sidecar_issues
        )
        base_ref = str(record.get("baseRefName") or base_branch or "HEAD")
        skipped = self._local_landed_or_closed_skip(
            pr_key=pr_key,
            record=record,
            issue_number=issue_number,
            issue_live=issue_live,
            branch=branch,
            base_ref=base_ref,
            head=head,
        )
        if skipped is not None:
            results["skipped"].append(skipped)
            continue
        needs_build = (
            status == LOCAL_PENDING_STATUS
            or packet_head != head
            or not prompt_path.exists()
            or packet_meta.get("prompt_template_sha") != template_sha
        )
        if (
            needs_build
            and not issue_live
            and status == "approved"
            and packet_head is not None
            and packet_head != head
        ):
            if approval_survives_head_move(
                self.repo_root,
                str(record.get("baseRefName") or base_branch or "HEAD"),
                branch,
                self._review_decision(pr_number),
            ):
                needs_build = False
        if not needs_build or issue_live:
            continue
        outcome = self._local_build_packet(
            pr_number,
            issue_number,
            record,
            issue_entry,
            branch=branch,
            head=head,
            base_branch=base_branch,
        )
        if outcome is not None:
            results["packets"].append(outcome)
    return results


def _local_build_packet(
    self,
    pr_number: int,
    issue_number: int,
    record: dict[str, Any],
    issue_entry: dict[str, Any],
    *,
    branch: str,
    head: str,
    base_branch: str | None,
) -> dict[str, Any] | None:
    base_ref = str(record.get("baseRefName") or base_branch or "HEAD")
    diff = branch_diff(self.repo_root, base_ref, branch)
    if diff is None:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state = self._record_event(
                state,
                "local_review_packet_failed",
                {
                    "issue_number": issue_number,
                    "pr_number": pr_number,
                    "branch": branch,
                    "base_ref": base_ref,
                    "reason": "diff_failed",
                },
                level="warning",
            )
            self.write_gate.save_state(state)
        return {"issue": issue_number, "ok": False, "reason": "diff_failed"}

    pr_dir = self.paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = pr_dir / "review-prompt.md"
    diff_path = pr_dir / "diff.patch"
    pr_json_path = pr_dir / "pr.json"
    decision_path = pr_dir / "review-decision.json"
    checks_path = pr_dir / "checks.json"
    template_sha = prompt_template_digest("review_local.md", self.prompt_dirs)
    diff_path.write_text(diff, encoding="utf-8")

    test_adequacy_section = ""
    if self.config.test_adequacy.enabled:
        test_adequacy_verdict = check_test_adequacy(
            diff,
            local_pr_dict({**record, "headRefOid": head}),
            self.config.test_adequacy,
        )
        if not test_adequacy_verdict.ok:
            self.write_gate.transition(self.gh, self.config.labels, issue_number, "review_started")
            self.record_local_review(
                pr_number,
                "request_changes",
                summary=_wf.render_test_adequacy_summary(
                    test_adequacy_verdict, self.config.test_adequacy.exempt_marker
                ),
                reviewed_head=head,
                verdict_provenance="test_adequacy_auto_reject",
            )
            return {
                "issue": issue_number,
                "ok": True,
                "auto_reject": True,
                "head": head,
                "branch": branch,
            }
        test_adequacy_section = _wf.render_test_adequacy_section(
            test_adequacy_verdict.facts, test_adequacy_verdict.warnings
        )

    merged_warnings = check_operator_containment(self.repo_root, diff, pr_number)
    janitor_section = _wf._janitor_section(merged_warnings) if merged_warnings else ""
    static_probe_section = ""
    if self.config.coverage_probe.enabled:
        static_probe_section = _wf.render_static_probe_section(
            _wf.run_static_probe(diff, self.repo_root, self.config.coverage_probe)
        )
    over_cap_section = ""
    if self.config.review_dispatch.file_size_cap_lines > 0:
        over_cap_section = _wf.render_over_cap_section(
            _wf._over_cap_file_findings(
                diff, self.repo_root, self.config.review_dispatch.file_size_cap_lines
            )
        )
    attachment_budget_section = self._build_attachment_budget_section(diff, pr_number)
    existing_decision = self._review_decision(pr_number)
    prior_review_section = (
        self._build_prior_review_section(pr_dir, existing_decision, head)
        if _review_interdiff.is_round2_review(existing_decision)
        else ""
    )
    round_facts = _review_interdiff.packet_round_facts(
        pr_dir, existing_decision, head, cfg=self.config.review_dispatch
    )
    live_issue = self.gh.issue_view(issue_number)
    series_issue = live_issue or {**issue_entry, "number": issue_number}
    series_context = None
    if series_issue and issue_may_be_series(series_issue):
        series_context = build_series_context(series_issue, self.gh.issue_list(state="open"))
    prompt = self._render(
        "review_local.md",
        {
            "pr_number": pr_number,
            "issue_number": issue_number,
            "issue_title": issue_entry.get("title") or record.get("title") or "",
            "branch_name": branch,
            "head_sha": head,
            "base_ref": base_ref,
            "pr_json_path": str(pr_json_path),
            "diff_path": str(diff_path),
            "diff_size_section": _wf._diff_size_section(
                diff, self.config.review_dispatch.diff_line_threshold, diff_path
            ),
            "janitor_section": janitor_section,
            "test_adequacy_section": test_adequacy_section,
            "static_probe_section": static_probe_section,
            "series_units_section": render_series_units_section(series_context),
            "production_caller_rule": render_production_caller_rule(series_context),
            "over_cap_section": over_cap_section,
            "attachment_budget_section": attachment_budget_section,
            "prior_review_section": prior_review_section,
            "incremental_review_procedure": round_facts.procedure,
        },
    )
    prompt_path.write_text(prompt, encoding="utf-8")

    live_head = branch_head_sha(self.repo_root, branch)
    if live_head != head:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state = self._record_event(
                state,
                "review_packet_discarded_head_moved",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "packet_head_sha": head,
                    "live_head_sha": live_head,
                    "local": True,
                },
                level="warning",
            )
            self.write_gate.save_state(state)
        return {"issue": issue_number, "ok": False, "reason": "head_moved"}

    pr_json = {
        "number": pr_number,
        "local": True,
        "title": issue_entry.get("title") or record.get("title") or "",
        "url": "",
        "state": "OPEN",
        "headRefName": branch,
        "headRefOid": head,
        "baseRefName": base_ref,
        "isCrossRepository": False,
        "issue_number": issue_number,
        "labels": [],
        "prompt_template_sha": template_sha,
        "review_turn_cap_structure_multiplier": _wf.structure_turn_cap_multiplier(
            _wf._max_touched_file_line_count(diff, self.repo_root),
            self.config.review_dispatch,
        ),
        "review_turn_cap_max_touched_lines": _wf._max_touched_file_line_count(
            diff, self.repo_root
        ),
        "packet_built_at": _wf.utc_now(),
    }
    self._write_json(pr_json_path, pr_json)
    self._write_json(checks_path, [])

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        _existing = state["prs"].get(str(pr_number), {})

        live_decision = self._review_decision(pr_number)
        live_decision_value = live_decision.get("decision")
        live_reviewed_head_sha = live_decision.get("reviewed_head_sha")
        voided_stale_verdict = live_decision_value in (
            "approved",
            "request_changes",
            "blocked",
        ) and (live_reviewed_head_sha is None or live_reviewed_head_sha != head)
        if not decision_path.exists() or voided_stale_verdict:
            if voided_stale_verdict:
                record_decision(
                    pr_dir,
                    {
                        **live_decision,
                        "verdict_provenance": live_decision.get("verdict_provenance"),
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
                head,
                archive_round=False,
            )

        state["prs"][str(pr_number)] = {
            **_existing,
            "number": pr_number,
            "local": True,
            "issue_number": issue_number,
            "branch": branch,
            "headRefName": branch,
            "headRefOid": head,
            "baseRefName": base_ref,
            "title": pr_json["title"],
            "prompt_path": str(prompt_path),
            "decision_path": str(decision_path),
            **({"decision": "pending"} if voided_stale_verdict else {}),
            "status": "reviewing",
            "janitor_ok": True,
            "janitor_failures": [],
            "janitor_warnings": list(merged_warnings),
            "consecutive_failed_merge_attempts": 0,
            **step(_existing, PacketBuilt(head)).fields,
            "no_op_rework_attempts": 0,
            "no_op_rework_attempts_last_head": None,
            **round_facts.stamp,
            "conflict_rework_attempts": 0,
            "conflict_rework_attempts_last_head": None,
        }
        _issue_entry = state["issues"].get(str(issue_number), {})
        state["issues"][str(issue_number)] = {
            **_issue_entry,
            "number": issue_number,
            "status": "reviewing",
            "branch_name": branch,
            "merge_alert": "OK",
        }
        state = self._record_event(
            state,
            "review_packet",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "local": True,
                "review_turn_cap_structure_multiplier": pr_json[
                    "review_turn_cap_structure_multiplier"
                ],
                "review_turn_cap_max_touched_lines": pr_json["review_turn_cap_max_touched_lines"],
                **round_facts.stamp,
            },
        )
        self.write_gate.save_state(state)

    self.write_gate.transition(self.gh, self.config.labels, issue_number, "review_started")
    return {"issue": issue_number, "ok": True, "head": head, "branch": branch}


@fleet_review_lock(lambda data: CommandResult(True, "local review dispatch pass", data))
def _local_dispatch_reviewers(self, *, now: Any = None, launch_lock: Any = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "claimed": [],
        "launched": [],
        "failed": [],
        "skipped": [],
        "escalated": [],
    }
    cfg = self.config.review_dispatch
    policy = ClaimPolicy.from_config(cfg)
    stage_policy = dataclasses.replace(policy, max_attempts=sys.maxsize, max_turn_limit_misses=0)
    state = _wf.load_state_locked(self.paths.state_file)
    candidates: list[dict[str, int]] = []
    escalated: list[int] = []
    for pr_key, record in sorted(local_pr_records(state).items(), key=lambda kv: int(kv[0])):
        if record.get("status") != "reviewing":
            continue
        rd_status = record.get("review_dispatch_status")
        if rd_status in ("review_dispatch_pending", "review_dispatch_dispatched"):
            if not claimable(
                record,
                policy,
                now=now,
                is_alive=lambda record=record: _wf._reviewer_pid_alive(record),
            ):
                continue
        if rd_status == "review_dispatch_failed":
            if not claimable(record, stage_policy, now=now, is_alive=lambda: False):
                continue
        decision = self._review_decision(int(pr_key))
        if decision.get("decision") in ("approved", "request_changes", "blocked"):
            continue
        prompt_path = self.paths.prs / f"pr-{pr_key}" / "review-prompt.md"
        if not prompt_path.exists():
            continue
        if cap_reached(record, policy) is not None:
            escalated.append(int(pr_key))
            continue
        candidates.append({"pr": int(pr_key), "issue": int(record.get("issue_number") or pr_key)})

    resolved_now = now if now is not None else self.host.clock.now()
    selection = _wf._select_review_dispatch_candidates(
        candidates,
        state,
        cfg,
        self._layout.reviews_dir,
        self.paths.state_file,
        resolved_now,
        None,
        False,
        fleet_cap=None,
    )
    selected = [c["pr"] for c in selection.selected]
    selected_set = set(selected)
    result["skipped"] = [c["pr"] for c in selection.dispatchable if c["pr"] not in selected_set]
    result["escalated_skipped"] = selection.escalated_skipped

    for pr_number in escalated:
        record = state["prs"].get(str(pr_number), {})
        escalation_reason = cap_reached(record, policy)
        issue_number = int(record.get("issue_number") or pr_number)
        with _wf.state_lock(self.paths.state_file):
            locked = _wf.load_state(self.paths.state_file)
            status = "escalated"
            locked["prs"][str(pr_number)] = {
                **(locked["prs"].get(str(pr_number)) or {}),
                "status": status,
                "escalation_reason": escalation_reason,
            }
            locked = _wf._escalate_issue(
                locked,
                issue_number,
                reason=escalation_reason,
                reason_class="mechanical",
            )
            locked = self._record_event(
                locked,
                "review_dispatch_escalated",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "reason": escalation_reason,
                    "local": True,
                },
            )
            self.write_gate.save_state(locked)
        self.write_gate.transition(
            self.gh,
            self.config.labels,
            issue_number,
            _wf._escalation_edge("escalated", "mechanical"),
        )
        result["escalated"].append(pr_number)

    if not selected:
        return result
    role_sel = role_selection.select_for_config(self.config.reviewer.chain, self.config)
    if role_sel.exhausted:
        chain_fields = role_sel.report_fields()
        chain_fields["chain_skipped"] = chain_fields.pop("skipped")
        return {
            **result,
            "deferred_reason": role_sel.exhausted_reason_or("reviewer_chain_exhausted"),
            **chain_fields,
            "skipped": [*result["skipped"], *selected],
        }
    role_cfg = role_selection.reviewer_config_for(self.config, role_sel)

    lock_deferral = fleet_review_lock_deferral(self, launch_lock)
    if lock_deferral is not None:
        return {**result, **lock_deferral, "skipped": [*result["skipped"], *selected]}
    fleet_cap = read_fleet_review_cap(self)
    if fleet_cap is not None:
        clamped = fleet_cap.available < len(selected)
        result.update(fleet_cap.report_fields(clamped=clamped))
        result["skipped"] = [*result["skipped"], *selected[fleet_cap.available :]]
        selected = selected[: fleet_cap.available]
        if not selected:
            return result

    def _head(pr_number: int) -> tuple[str, str] | str:
        record = (
            _wf.load_state_locked(self.paths.state_file).get("prs", {}).get(str(pr_number), {})
        )
        branch = str(record.get("branch") or record.get("headRefName") or "")
        if not branch:
            return "branch missing on record"
        head_sha = self._read_packet_head_oid(pr_number)
        if not head_sha:
            return "packet head missing"
        return branch, head_sha

    subjects = [
        ReviewSubject(n, int((state["prs"].get(str(n), {}) or {}).get("issue_number") or n))
        for n in selected
    ]
    report = run_reviewer_dispatch(
        self,
        subjects,
        role_sel=role_sel,
        role_cfg=role_cfg,
        differences=DispatchDifferences(
            resolve_head=_head,
            stamp_issue_number=False,
            quota=QuotaConsequence.LEDGER_ONLY,
            event_shape=DispatchEventShape.LOCAL,
            event_extras={},
        ),
    )

    result["claimed"] = list(report.claimed)
    result["launched"] = list(report.launched)
    result["failed"] = list(report.failed)
    result["quota_hit"] = report.quota_hit
    return result


def record_local_review(
    self,
    pr_number: int,
    decision: str,
    summary: str = "",
    summary_file: Path | None = None,
    comment: bool = False,
    reviewed_head: str | None = None,
    required_changes: Sequence[str] | None = None,
    session_metrics: dict[str, Any] | None = None,
    *,
    verdict_provenance: str,
    allow_stale_head: bool = False,
    verdict_source: str | None = None,
) -> CommandResult:
    verdict = verdict_recording.derive_verdict(
        decision,
        verdict_provenance=verdict_provenance,
        summary=summary,
        summary_file=summary_file,
        required_changes=required_changes,
        human_decision_markers=self.config.review.human_decision_markers,
        differences=_LOCAL_DIFFERENCES,
        operator_released_head=verdict_recording.operator_release_lookup(
            self.paths.state_file,
            pr_number,
            lambda r: (
                reviewed_head
                or branch_head_sha(self.repo_root, verdict_recording.record_branch_name(r))
            ),
        ),
    )
    if isinstance(verdict, CommandResult):
        return verdict
    decision = verdict.decision
    summary_text = verdict.summary_text
    effective_required_changes = verdict.required_changes
    findings_channel = verdict.findings_channel
    reclassified_human_call = verdict.reclassified_human_call

    pr_dir = self.paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)

    guard_state = _wf.load_state_locked(self.paths.state_file)
    pr_state = (guard_state.get("prs") or {}).get(str(pr_number), {})
    if not is_local_pr_record(pr_state):
        return CommandResult(
            False,
            f"prs[{pr_number}] is not a local-lane record",
            {"pr": pr_number, "reason": "not_local_record"},
        )
    issue_number = pr_state.get("issue_number")
    issue_number = int(issue_number) if issue_number is not None else pr_number
    branch = str(pr_state.get("branch") or pr_state.get("headRefName") or "")

    def _post_issue_comment(body: str) -> str | None:
        try:
            body_path = pr_dir / "verdict-comment.md"
            body_path.write_text(body, encoding="utf-8")
            self.gh.issue_comment(issue_number, body_path)
        except (GitHubError, OSError) as exc:
            return str(exc)
        return None

    terminal_refusal = (
        CommandResult(
            False,
            f"local record {pr_number} is already {pr_state.get('status')}; verdict not recorded",
            {
                "pr": pr_number,
                "issue": issue_number,
                "reason": "pr_terminal_state",
                "terminal": True,
            },
        )
        if pr_state.get("status") in ("merged", "closed")
        else None
    )
    subject = verdict_recording.VerdictSubject(
        pr_number=pr_number,
        issue_number=issue_number,
        terminal_refusal=terminal_refusal,
        escalated_refusal=CommandResult(
            False,
            f"local record {pr_number} is escalated; verdict not recorded "
            "(unescalate the issue first)",
            {"pr": pr_number, "issue": issue_number, "reason": "pr_escalated", "escalated": True},
        ),
        guard_state=lambda: guard_state,
        live_head=lambda: branch_head_sha(self.repo_root, branch) if branch else None,
        post_comment=_post_issue_comment,
    )
    refusal = verdict_recording.check_recordable(subject)
    if refusal is not None:
        return refusal

    packet_head_sha = self._read_packet_head_oid(pr_number)
    pinned = verdict_recording.pin_reviewed_head(
        subject,
        packet_head_sha=packet_head_sha,
        reviewed_head=reviewed_head,
        allow_stale_head=allow_stale_head,
        differences=_LOCAL_DIFFERENCES,
    )
    if isinstance(pinned, CommandResult):
        return pinned
    reviewed_head_sha = pinned.sha
    reviewed_head_source = pinned.source
    live_head_sha = pinned.live_head_sha

    diff = self._read_packet_diff(pr_number) if reviewed_head_source == "packet" else None
    if diff is None:
        diff = branch_diff(
            self.repo_root,
            str(pr_state.get("baseRefName") or local_base_branch(self.repo_root) or "HEAD"),
            reviewed_head_sha,
        )
    content = verdict_recording.reviewed_content(diff)
    reviewed_patch_id = content.patch_id
    reviewed_at = _wf.utc_now()

    decision_path = pr_dir / "review-decision.json"
    round_number = 0
    rework_path: str | None = None

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        pr_state = (state.get("prs") or {}).get(str(pr_number), {})
        outcome = verdict_rules.decide_rework(
            decision=decision,
            reviewed_head_sha=reviewed_head_sha,
            prior_head_sha=pr_state.get("reviewed_head_sha"),
            prior_count=int(pr_state.get("request_changes_count", 0)),
            max_rework_cycles=self.config.review.max_rework_cycles,
            rescue_enabled=False,
            rescue_attempted=bool(pr_state.get("rescue_attempted")),
            summary_text=summary_text,
        )
        escalated = outcome.escalated
        request_changes_count = outcome.request_changes_count

        decision_round = verdict_recording.write_decision_round(
            pr_dir,
            subject,
            decision=decision,
            summary_text=summary_text,
            required_changes=effective_required_changes,
            findings_channel=findings_channel,
            reclassified_human_call=reclassified_human_call,
            verdict_provenance=verdict_provenance,
            verdict_source=verdict_source,
            pinned=pinned,
            content=content,
            body_sha256=None,
            external_findings=None,
            ingestion_before=None,
            escalated=escalated,
            reviewed_at=reviewed_at,
            next_round_number=_wf._next_round_number,
            differences=_LOCAL_DIFFERENCES,
        )
        round_number = decision_round.round_number
        round_dir = decision_round.round_dir
        provenance_caveat = decision_round.provenance_caveat
        if decision == "request_changes" and not escalated:
            rework_path = str(
                self._write_rework_prompt(
                    local_pr_dict(
                        {**pr_state, "headRefOid": reviewed_head_sha, "issue_number": issue_number}
                    ),
                    issue_number,
                    summary_text,
                )
            )
            _wf._write_text_atomic(
                round_dir / "rework-prompt.md",
                Path(rework_path).read_text(encoding="utf-8"),
            )
            _wf._write_text_atomic(
                round_dir / "rework-dispatch-note.txt",
                (pr_dir / "rework-dispatch-note.txt").read_text(encoding="utf-8"),
            )

        state = verdict_rules.record_verdict(
            self.write_gate,
            state,
            pr_number=pr_number,
            issue_number=issue_number,
            decision=decision,
            outcome=outcome,
            pr_state=pr_state,
            decision_path=str(decision_path),
            reviewed_head_sha=reviewed_head_sha,
            reviewed_patch_id=reviewed_patch_id,
            verdict_provenance=verdict_provenance,
            session_metrics=session_metrics,
            summary_text=summary_text,
            required_changes=effective_required_changes,
            findings_channel=findings_channel,
            reclassified_human_call=reclassified_human_call,
            record_extras={"local": True},
            event_extras={"local": True},
            utc_now=_wf.utc_now,
        )
        self.write_gate.save_state(state)

    label_error: dict[str, Any] | None = None
    label_edge = verdict_rules.choose_label_edge(
        self.gh, issue_number, decision=decision, escalated=escalated
    )
    if label_edge is not None and label_edge.skip_issue_closed:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state = self._record_event(
                state,
                "rework_label_skipped_issue_closed",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "decision": decision,
                    "escalated": escalated,
                },
                level="warning",
            )
            self.write_gate.save_state(state)
    elif label_edge is not None:
        transition_result = self.write_gate.transition(
            self.gh, self.config.labels, issue_number, label_edge.edge
        )
        label_error = verdict_rules.label_error(label_edge.error_edge, transition_result)

    if not escalated and (comment or self.config.review.post_verdict_comment):
        comment_error = verdict_recording.post_verdict_comment(
            subject,
            round_number=round_number,
            decision=decision,
            summary_text=summary_text,
            provenance_caveat=provenance_caveat,
            required_changes=effective_required_changes,
            findings_channel=findings_channel,
        )
        if comment_error is not None:
            label_error = verdict_recording.with_comment_error(label_error, comment_error)

    source_note = f"head from {reviewed_head_source}"
    if escalated:
        message = (
            f"review recorded — rework cap ({self.config.review.max_rework_cycles}) "
            f"reached, escalated to human ({source_note})"
        )
    else:
        message = f"review recorded ({source_note})"
    if reclassified_human_call is not None:
        message += (
            " — request_changes reclassified as blocked: finding "
            f"{reclassified_human_call[0]!r} asks for a human/operator decision"
        )
    if label_error:
        message += f" (label update failed: {label_error.get('outcome', label_error)})"
    return CommandResult(
        True,
        message,
        {
            "pr": pr_number,
            "issue": issue_number,
            "decision": decision,
            "decision_path": str(decision_path),
            "reviewed_head_sha": reviewed_head_sha,
            "reviewed_head_source": reviewed_head_source,
            "live_head_sha": live_head_sha,
            "packet_head_sha": packet_head_sha,
            "rework_path": rework_path,
            "escalated": escalated,
            "request_changes_count": request_changes_count,
            "reclassified_from": (
                "request_changes" if reclassified_human_call is not None else None
            ),
            "label_error": label_error,
            "local": True,
        },
    )


def _local_dispatch_rework(self) -> dict[str, Any]:
    result: dict[str, Any] = {
        "dispatched": [],
        "failed": [],
        "skipped": [],
        "operator_claimed_skipped": [],
    }
    state = _wf.load_state_locked(self.paths.state_file)
    operator_claimed = _wf.operator_claimed_issues(state)
    candidates: list[int] = []
    for pr_key, record in sorted(local_pr_records(state).items(), key=lambda kv: int(kv[0])):
        issue_number = int(record.get("issue_number") or pr_key)
        issue_entry = (state.get("issues") or {}).get(str(issue_number), {})
        if issue_entry.get("status") != "rework_requested":
            continue
        if issue_number in operator_claimed:
            result["operator_claimed_skipped"].append(issue_number)
            continue
        prompt_path = self.paths.prs / f"pr-{pr_key}" / "rework-prompt.md"
        if not prompt_path.exists():
            result["skipped"].append({"issue": issue_number, "reason": "missing_rework_prompt"})
            continue
        candidates.append(int(pr_key))

    if not candidates:
        return result

    decision = issue_worker_launch_permit(self, len(candidates), acquire=try_acquire_fleet_lock)
    if isinstance(decision, WorkerLaunchDeferral):
        return _defer_local_rework(
            self, result, candidates, decision.reason, **decision.report_fields()
        )
    with decision as permit:
        resume = fleet_provider_throttle.decide_for_app(self, selection=permit.role_selection)
        if resume.deferred:
            return _defer_local_rework(
                self,
                result,
                candidates,
                str(resume.deferred_reason),
                throttled_until=resume.deferral_data()["throttled_until"],
            )
        candidates = candidates[: resume.cap_limit(len(candidates))]
        if permit.max_launches < len(candidates):
            _defer_local_rework(
                self,
                result,
                candidates[permit.max_launches :],
                REASON_CONCURRENCY_CAP,
                **permit.governor.report_fields(),
            )
            candidates = candidates[: permit.max_launches]
        if not candidates:
            return result
        return _launch_local_rework(self, state, candidates, result, permit, resume)


def _defer_local_rework(
    self, result: dict[str, Any], candidates: list[int], reason: str, **fields: Any
) -> dict[str, Any]:
    for pr_number in candidates:
        result["skipped"].append({"issue": pr_number, "reason": reason})
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        state = self._record_event(
            state,
            "dispatch_deferred",
            {
                "lane": "local_dispatch_rework",
                "deferred_reason": reason,
                "pr_numbers": list(candidates),
                "local": True,
                **fields,
            },
        )
        self.write_gate.save_state(state)
    return result


def _launch_local_rework(
    self,
    state: dict[str, Any],
    candidates: list[int],
    result: dict[str, Any],
    permit: WorkerLaunchPermit,
    resume: fleet_provider_throttle.ResumeDecision,
) -> dict[str, Any]:
    requests: list[SessionRequest] = []
    request_issues: dict[int, int] = {}
    for pr_number in candidates:
        record = (state.get("prs") or {}).get(str(pr_number), {})
        issue_number = int(record.get("issue_number") or pr_number)
        issue_entry = (state.get("issues") or {}).get(str(issue_number), {})
        try:
            live_issue = self.gh.issue_view(issue_number)
        except (GitHubError, ValueError):
            live_issue = None
        label_source = (
            live_issue if isinstance(live_issue, dict) and "labels" in live_issue else issue_entry
        )
        requests.append(
            SessionRequest(
                issue_number=issue_number,
                issue_title=str(issue_entry.get("title") or record.get("title") or ""),
                prompt_path=self.paths.prs / f"pr-{pr_number}" / "rework-prompt.md",
                branch_name=str(record.get("branch") or record.get("headRefName") or ""),
                rework=True,
                labels=tuple(sorted(label_names(label_source))),
            )
        )
        request_issues[pr_number] = issue_number

    claim_stamp = _wf.utc_now()
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        for pr_number in candidates:
            issue_number = request_issues[pr_number]
            issue_entry = state["issues"].get(str(issue_number), {})
            entry = {
                **issue_entry,
                "number": issue_number,
                "status": "dispatch_pending",
                "dispatch_pending_at": claim_stamp,
            }
            _wf.clear_dead_worker_failure_kind(entry)
            state["issues"][str(issue_number)] = entry
        self.write_gate.save_state(state)

    launch_requests, superseded_failures = (
        superseded_worker_reap._reap_superseded_workers_for_launch(
            requests,
            state.get("issues") or {},
            self._layout.sessions_dir,
            repo_root=self.repo_root,
            worktrees_dir=self._layout.worktrees,
            adapter_label=lambda _request: self.config.worker.harness,
            write_gate=self.write_gate,
        )
    )

    dispatch_results = list(superseded_failures)
    if launch_requests:
        dispatch_results.extend(
            _launch_workers(self, permit, self._adapter_settings(), launch_requests)
        )
        fleet_provider_throttle.note_probe_from_results(self, resume, dispatch_results)
    successful = {r.issue_number for r in dispatch_results if r.ok}
    failed_map = {
        r.issue_number: (r.error or "dispatch failed") for r in dispatch_results if not r.ok
    }

    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        for request in requests:
            issue_number = request.issue_number
            ok = issue_number in successful
            issue_entry = state["issues"].get(str(issue_number), {})
            entry = {
                **issue_entry,
                "number": issue_number,
                "branch_name": request.branch_name,
                "prompt_path": str(request.prompt_path),
                "status": "dispatched" if ok else "rework_requested",
                "dispatched_at": _wf.utc_now() if ok else None,
            }
            entry.pop("dispatch_pending_at", None)
            if ok:
                stamp_worker_process(
                    entry,
                    next((r for r in dispatch_results if r.issue_number == issue_number), None),
                )
            state["issues"][str(issue_number)] = entry
            if not ok:
                result["failed"].append(
                    {"issue": issue_number, "error": failed_map.get(issue_number)}
                )
            else:
                result["dispatched"].append(issue_number)
        state = self._record_event(
            state,
            "dispatch_rework",
            {
                "issue_numbers": sorted(successful),
                "failed_issue_numbers": sorted(failed_map),
                "local": True,
            },
        )
        self.write_gate.save_state(state)

    for issue_number in sorted(successful):
        self.write_gate.transition(self.gh, self.config.labels, issue_number, "rework_dispatched")
    return result
