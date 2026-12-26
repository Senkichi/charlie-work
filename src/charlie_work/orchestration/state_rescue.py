from __future__ import annotations

from typing import Any

from charlie_work import layout
from charlie_work import rescue as rescue_helpers
from charlie_work.github import GitHubError
from charlie_work.labels import TransitionOutcome
from charlie_work.rescue_review import extract_report_body
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult


def _partition_rescue_candidates(
    self, candidates: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rescue_snapshot = _wf.load_state_locked(self.paths.state_file)
    normal_candidates: list[dict[str, Any]] = []
    rescue_review_results: list[dict[str, Any]] = []
    for c in candidates:
        pr_state = rescue_snapshot.get("prs", {}).get(str(c["pr"]), {})
        if not pr_state.get("rescue_attempted"):
            normal_candidates.append(c)
            continue
        if pr_state.get("status") == "escalated":
            continue
        result = self._process_rescue_review(c)
        rescue_review_results.append({"pr": c["pr"], **result.data})
    return normal_candidates, rescue_review_results


def _process_rescue_review(self, candidate: dict[str, Any]) -> CommandResult:
    pr_number = int(candidate["pr"])
    issue_number = candidate.get("issue")

    if self.dry_run:
        return CommandResult(
            True,
            f"dry-run: would run rescue review for PR #{pr_number}",
            {
                "pr": pr_number,
                "issue": issue_number,
                "rescue_review_decision": "dry-run",
                "dry_run": True,
            },
        )

    pr = self.gh.pr_view(pr_number)
    head_sha = str(pr.get("headRefOid") or "")
    branch = str(pr.get("headRefName") or "")
    pr_state = _wf.load_state_locked(self.paths.state_file).get("prs", {}).get(str(pr_number), {})
    cause = str(pr_state.get("rescue_cause") or "unknown")

    pr_dir = self.paths.prs / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    diff_text = self.gh.pr_diff(pr_number) or ""
    prompt_text = rescue_helpers.build_rescue_review_prompt(
        pr_number=pr_number,
        issue_number=issue_number,
        branch=branch,
        diff_text=diff_text,
        cause=cause,
    )
    prompt_path = pr_dir / "rescue-review-prompt.md"
    report_path = pr_dir / "rescue-review-report.md"
    cfg = self.config.rescue
    cf_result = _wf.run_cross_family_review(
        model=cfg.reviewer_model,
        command=cfg.reviewer_command,
        repo_root=self.repo_root,
        prompt_text=prompt_text,
        prompt_path=prompt_path,
        report_path=report_path,
        timeout_seconds=cfg.reviewer_timeout_seconds,
        head_ref_oid=head_sha,
        tmp_dir=pr_dir / layout.WORKER_TMP_DIRNAME,
        config=self.config,
    )

    verdict: dict[str, Any] | None = None
    if cf_result.ok and report_path.exists():
        report_text = extract_report_body(report_path.read_text(encoding="utf-8"))
        verdict = _wf._extract_verdict_from_text(report_text)

    if verdict is not None and verdict["decision"] == "approved":
        result = self.record_review(
            pr_number,
            "approved",
            summary=verdict["summary"],
            reviewed_head=head_sha,
            required_changes=verdict["required_changes"],
            verdict_provenance="rescue_review",
        )
        return CommandResult(
            True,
            f"PR #{pr_number} rescue review approved — {result.message}",
            {
                "rescue_review_decision": "approved",
                "cross_family_report": str(report_path),
                "record_review": result.data,
            },
        )

    verdict_summary = verdict["summary"] if verdict else (cf_result.error or "")
    comment_body = rescue_helpers.build_rescue_escalation_comment(
        cause=cause,
        rescue_branch=branch,
        rescue_head_sha=head_sha,
        cross_family_report_path=str(report_path),
        verdict_summary=verdict_summary,
    )
    label_error: dict[str, Any] | None = None
    rescue_reason_class = (
        "judgment" if verdict is not None and verdict["decision"] == "blocked" else "mechanical"
    )
    rescue_escalation_reason = f"rescue_review_{cause}"
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        state = _wf._escalate_issue(
            state,
            issue_number,
            reason=rescue_escalation_reason,
            reason_class=rescue_reason_class,
            pr_number=pr_number,
        )
        state = self._record_event(
            state,
            "rescue_review_escalated",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "cause": cause,
                "rescue_branch": branch,
                "rescue_head_sha": head_sha,
                "cross_family_report": str(report_path),
                "cross_family_ok": cf_result.ok,
                "verdict_decision": verdict["decision"] if verdict else None,
            },
        )
        _wf.save_state(self.paths.state_file, state)
    if issue_number is not None:
        rescue_edge = _wf._escalation_edge("escalated", rescue_reason_class)
        result = _wf.transition(
            self.gh,
            self.config.labels,
            int(issue_number),
            rescue_edge,
            state_path=self.paths.state_file,
            repo=self.repo_root.name,
        )
        if result.outcome != TransitionOutcome.APPLIED:
            label_error = {
                "edge": rescue_edge,
                "outcome": result.outcome.value,
                "add_failures": result.add_failures,
                "remove_failures": result.remove_failures,
            }
    try:
        self._comment_pr(pr_number, comment_body)
    except GitHubError as exc:
        label_error = {**(label_error or {}), "comment_error": str(exc)}
    return CommandResult(
        True,
        f"PR #{pr_number} rescue review did not approve — escalated to human",
        {
            "rescue_review_decision": verdict["decision"] if verdict else "unparseable",
            "cross_family_report": str(report_path),
            "cross_family_ok": cf_result.ok,
            "escalated": True,
            "label_error": label_error,
        },
    )
