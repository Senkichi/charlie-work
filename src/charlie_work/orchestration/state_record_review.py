from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from charlie_work.github import GitHubError
from charlie_work.local_work_park import publishes_pull_requests
import charlie_work.verdict_recording as verdict_recording
import charlie_work.verdict_rules as verdict_rules
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult

_PR_DIFFERENCES = verdict_recording.VerdictDifferences(
    wording=verdict_recording.VerdictWording(
        invalid_decision="decision must be approved, request_changes, or blocked",
        invalid_provenance="verdict_provenance must be one of: {allowed}",
        head_noun="PR",
        reviewed_head_flag="--reviewed-head",
        choose_head_hint="use --reviewed-head to choose",
    ),
    stringify_required_changes=False,
    local_decision_fields=False,
)


def record_review(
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
    if not publishes_pull_requests(self.gh):
        return self.record_local_review(
            pr_number,
            decision,
            summary,
            summary_file,
            comment,
            reviewed_head,
            required_changes,
            session_metrics,
            verdict_provenance=verdict_provenance,
            allow_stale_head=allow_stale_head,
            verdict_source=verdict_source,
        )
    verdict = verdict_recording.derive_verdict(
        decision,
        verdict_provenance=verdict_provenance,
        summary=summary,
        summary_file=summary_file,
        required_changes=required_changes,
        human_decision_markers=self.config.review.human_decision_markers,
        differences=_PR_DIFFERENCES,
        operator_released_head=verdict_recording.operator_release_lookup(
            self.paths.state_file,
            pr_number,
            lambda _record: reviewed_head or (self.gh.pr_view(pr_number) or {}).get("headRefOid"),
        ),
    )
    if isinstance(verdict, CommandResult):
        return verdict
    decision = verdict.decision
    summary_text = verdict.summary_text
    effective_required_changes = verdict.required_changes
    findings_channel = verdict.findings_channel
    reclassified_human_call = verdict.reclassified_human_call

    pr = self.gh.pr_view(pr_number)
    issue_number = (
        _wf.linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=self.config.dispatch.branch_prefix,
            branch_issue_validator=self._make_branch_issue_validator(),
        )
        if pr
        else None
    )

    pr_github_state = str(pr.get("state") or "").upper() if pr else ""
    terminal_refusal = (
        CommandResult(
            False,
            f"PR #{pr_number} is {pr_github_state}; verdict not recorded "
            f"(terminal-state PR decision file is preserved)",
            {
                "pr": pr_number,
                "issue": issue_number,
                "reason": "pr_terminal_state",
                "terminal_state": pr_github_state,
            },
        )
        if pr and pr_github_state in ("MERGED", "CLOSED")
        else None
    )

    def _post_pr_comment(body: str) -> str | None:
        try:
            self._comment_pr(pr_number, body)
        except GitHubError as exc:
            return str(exc)
        return None

    subject = verdict_recording.VerdictSubject(
        pr_number=pr_number,
        issue_number=issue_number,
        terminal_refusal=terminal_refusal,
        escalated_refusal=CommandResult(
            False,
            f"PR #{pr_number} is escalated; verdict not recorded "
            f"(run `charlie unescalate --pr {pr_number}` to re-arm it first)",
            {"pr": pr_number, "issue": issue_number, "reason": "pr_escalated", "escalated": True},
        ),
        guard_state=lambda: _wf.load_state_locked(self.paths.state_file),
        live_head=lambda: pr.get("headRefOid") if pr else None,
        post_comment=_post_pr_comment,
    )
    refusal = verdict_recording.check_recordable(subject)
    if refusal is not None:
        return refusal

    pr_dir = self.paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)

    packet_head_sha = self._read_packet_head_oid(pr_number)
    pinned = verdict_recording.pin_reviewed_head(
        subject,
        packet_head_sha=packet_head_sha,
        reviewed_head=reviewed_head,
        allow_stale_head=allow_stale_head,
        differences=_PR_DIFFERENCES,
    )
    if isinstance(pinned, CommandResult):
        return pinned
    reviewed_head_sha = pinned.sha
    reviewed_head_source = pinned.source
    live_head_sha = pinned.live_head_sha

    diff: str | None = None
    if pr:
        if reviewed_head_source == "packet":
            diff = self._read_packet_diff(pr_number)
            if diff is None:
                diff = self.gh.pr_diff(pr_number)
        else:
            diff = self.gh.pr_diff(pr_number)
    content = verdict_recording.reviewed_content(diff)
    reviewed_patch_id = content.patch_id

    packet_body = self._read_packet_body(pr_number) if reviewed_head_source == "packet" else None
    if packet_body is not None:
        reviewed_body_sha256 = _wf._body_content_sha256(packet_body)
    elif isinstance(pr, dict) and "body" in pr:
        reviewed_body_sha256 = _wf._body_content_sha256(pr.get("body"))
    else:
        reviewed_body_sha256 = ""

    ingestion_before: str | None = None
    recorded_external_findings: list[str] | None = None
    if decision in {"request_changes", "blocked"}:
        previous_decision = self._review_decision(pr_number)
        previous_before = previous_decision.get("before")
        previous_reviewed_at = previous_decision.get("reviewed_at")
        since = (
            previous_before
            if isinstance(previous_before, str) and previous_before
            else (previous_reviewed_at if isinstance(previous_reviewed_at, str) else None)
        )
        before = _wf._commit_timestamp(self.gh, reviewed_head_sha)
        ingestion_before = before
        external_findings = _wf._collect_external_findings(
            self.gh, pr_number, since=since, before=before
        )
        if external_findings:
            if findings_channel == "vacuous":
                effective_required_changes = list(external_findings)
                findings_channel = "external"
            else:
                recorded_external_findings = list(external_findings)
    reviewed_at = _wf.utc_now()
    decision_path = pr_dir / "review-decision.json"
    round_number: int = 0
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        pr_state = state["prs"].get(str(pr_number), {})
        rework_path: str | None = None
        outcome = verdict_rules.decide_rework(
            decision=decision,
            reviewed_head_sha=reviewed_head_sha,
            prior_head_sha=pr_state.get("reviewed_head_sha"),
            prior_count=int(pr_state.get("request_changes_count", 0)),
            max_rework_cycles=self.config.review.max_rework_cycles,
            rescue_enabled=self.config.rescue.enabled,
            rescue_attempted=bool(pr_state.get("rescue_attempted")),
            summary_text=summary_text,
        )
        escalated = outcome.escalated
        rescue_dispatched = outcome.rescue_dispatched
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
            body_sha256=reviewed_body_sha256,
            external_findings=recorded_external_findings,
            ingestion_before=ingestion_before,
            escalated=escalated,
            reviewed_at=reviewed_at,
            next_round_number=_wf._next_round_number,
            differences=_PR_DIFFERENCES,
        )
        round_number = decision_round.round_number
        round_dir = decision_round.round_dir
        provenance_caveat = decision_round.provenance_caveat
        if decision == "request_changes" and not escalated:
            rework_path = str(self._write_rework_prompt(pr, issue_number, outcome.rework_summary))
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
            record_extras={"reviewed_body_sha256": reviewed_body_sha256},
            event_extras=(
                {"external_findings_count": len(recorded_external_findings)}
                if recorded_external_findings is not None
                else {}
            ),
            utc_now=_wf.utc_now,
        )
        _wf.save_state(self.paths.state_file, state)
    label_error: dict[str, Any] | None = None
    if issue_number is not None:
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
                _wf.save_state(self.paths.state_file, state)
        elif label_edge is not None:
            result = _wf.transition(
                self.gh,
                self.config.labels,
                issue_number,
                label_edge.edge,
                state_path=self.paths.state_file,
                repo=self.repo_root.name,
                pr_number=pr_number,
            )
            label_error = verdict_rules.label_error(label_edge.error_edge, result)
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
    if rescue_dispatched:
        message = (
            f"review recorded — rework cap ({self.config.review.max_rework_cycles}) "
            f"reached, rescue tier dispatched instead of escalating ({source_note})"
        )
    elif escalated:
        message = (
            f"review recorded — rework cap ({self.config.review.max_rework_cycles}) reached, "
            f"escalated to human ({source_note})"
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
            "decision": decision,
            "decision_path": str(decision_path),
            "reviewed_head_sha": reviewed_head_sha,
            "reviewed_head_source": reviewed_head_source,
            "live_head_sha": live_head_sha,
            "packet_head_sha": packet_head_sha,
            "rework_path": rework_path,
            "escalated": escalated,
            "rescue_dispatched": rescue_dispatched,
            "request_changes_count": request_changes_count,
            "reclassified_from": (
                "request_changes" if reclassified_human_call is not None else None
            ),
            "label_error": label_error,
        },
    )
