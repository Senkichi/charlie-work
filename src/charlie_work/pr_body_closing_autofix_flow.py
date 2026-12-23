from __future__ import annotations

from typing import Any

import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work.labels import TransitionOutcome
from charlie_work.pr_body_closing_autofix import (
    MAX_AUTOFIX_ATTEMPTS_PER_HEAD,
    AutofixOutcome,
    SCAN_UNAVAILABLE_REASON,
    AutofixResult,
    autofix_closing_keyword_pr_body,
    failing_runs_are_closing_keyword_gate_only,
)

_ATTEMPTS_KEY = "closing_keyword_autofix_attempts"
_ESCALATION_REASON = "pr_body_closing_keyword_autofix_failed"


def autofix_body_closing_kw(
    app: Any,
    pr: dict[str, Any],
    issue_number: int | None,
    verdict: Any,
    checks: list[dict[str, Any]] | None,
) -> CommandResult | None:
    if issue_number is None or not verdict.is_check_failure_block:
        return None
    pr_number = int(pr["number"])
    run_ids = failing_runs_are_closing_keyword_gate_only(
        checks, verdict.failed_required_checks, app.gh.actions_job
    )
    if run_ids is None:
        return None

    head_sha = str(pr.get("headRefOid") or "")
    state = _wf.read_state_snapshot(app.paths.state_file) or {}
    raw_attempts = ((state.get("prs") or {}).get(str(pr_number)) or {}).get(_ATTEMPTS_KEY)
    attempts_by_head = dict(raw_attempts) if isinstance(raw_attempts, dict) else {}
    attempts = int(attempts_by_head.get(head_sha, 0))
    if attempts >= MAX_AUTOFIX_ATTEMPTS_PER_HEAD:
        return _escalate_autofix_failure(
            app, pr_number, issue_number, head_sha, "attempt_cap_exceeded"
        )

    result = autofix_closing_keyword_pr_body(
        app.gh,
        pr_number=pr_number,
        issue_number=issue_number,
        run_ids=run_ids,
        branch_prefix=app.config.dispatch.branch_prefix,
        body_path=app.paths.prs / f"pr-{pr_number}" / "closing-keyword-autofix-body.md",
        rerun_already_running=_wf._is_rerun_already_running_error,
    )
    if result.outcome is AutofixOutcome.NOT_APPLICABLE:
        return None
    if result.outcome is AutofixOutcome.FAILED:
        return _escalate_autofix_failure(app, pr_number, issue_number, head_sha, result.reason)
    if result.outcome is AutofixOutcome.HELD:
        if result.reason == SCAN_UNAVAILABLE_REASON:
            _persist_attempts(app, pr_number, issue_number, head_sha, attempts_by_head)
            return CommandResult(
                False,
                f"PR #{pr_number} closing-keyword autofix held: PR scan unavailable, retrying",
                {"pr": pr_number, "issue": issue_number, "scan_unavailable": True},
            )
        return CommandResult(
            False,
            f"PR #{pr_number} closing-keyword autofix held: Lint run still in progress",
            {"pr": pr_number, "issue": issue_number, "already_running": True},
        )
    return _record_autofix(app, pr_number, issue_number, head_sha, attempts_by_head, result)


def _with_attempt(
    state: dict[str, Any],
    pr_number: int,
    issue_number: int,
    head_sha: str,
    attempts_by_head: dict[str, int],
) -> dict[str, Any]:
    state["prs"][str(pr_number)] = {
        **state["prs"].get(str(pr_number), {}),
        "number": pr_number,
        "issue_number": issue_number,
        _ATTEMPTS_KEY: {
            **attempts_by_head,
            head_sha: int(attempts_by_head.get(head_sha, 0)) + 1,
        },
    }
    return state


def _persist_attempts(
    app: Any,
    pr_number: int,
    issue_number: int,
    head_sha: str,
    attempts_by_head: dict[str, int],
) -> None:
    with _wf.state_lock(app.paths.state_file):
        state = _wf.load_state(app.paths.state_file)
        state = _with_attempt(state, pr_number, issue_number, head_sha, attempts_by_head)
        app.write_gate.save_state(state)


def _record_autofix(
    app: Any,
    pr_number: int,
    issue_number: int,
    head_sha: str,
    attempts_by_head: dict[str, int],
    result: AutofixResult,
) -> CommandResult:
    with _wf.state_lock(app.paths.state_file):
        state = _wf.load_state(app.paths.state_file)
        state = _with_attempt(state, pr_number, issue_number, head_sha, attempts_by_head)
        state = app._record_event(
            state,
            # event-consumer: audit-only -- the repair already happened (body edited,
            "pr_body_closing_keyword_autofixed",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "head_sha": head_sha,
                "body_edited": result.body_edited,
                "rewritten": list(result.rewritten),
                "run_ids": list(result.run_ids),
            },
        )
        app.write_gate.save_state(state)
    return CommandResult(
        False,
        f"PR #{pr_number} closing-keyword gate failure repaired by the orchestrator; "
        f"Lint re-run requested (run(s) {', '.join(str(r) for r in result.run_ids)})",
        {
            "pr": pr_number,
            "issue": issue_number,
            "closing_keyword_autofixed": True,
            "body_edited": result.body_edited,
            "rerun_run_ids": list(result.run_ids),
        },
    )


def _escalate_autofix_failure(
    app: Any, pr_number: int, issue_number: int, head_sha: str, reason: str
) -> CommandResult:
    with _wf.state_lock(app.paths.state_file):
        state = _wf.load_state(app.paths.state_file)
        state = _wf._escalate_issue(
            state,
            issue_number,
            reason=_ESCALATION_REASON,
            reason_class="mechanical",
            pr_number=pr_number,
            pr_extra={"closing_keyword_autofix_failure": reason},
        )
        state = app._record_event(
            state,
            # event-consumer: audit-only -- terminal record of the escalation that
            "pr_body_closing_keyword_autofix_failed",
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "head_sha": head_sha,
                "reason": reason,
            },
        )
        app.write_gate.save_state(state)

    edge = _wf._escalation_edge("escalated", "mechanical")
    transition_result = app.write_gate.transition(app.gh, app.config.labels, issue_number, edge)
    label_error = None
    if transition_result.outcome != TransitionOutcome.APPLIED:
        label_error = {"edge": edge, "outcome": transition_result.outcome.value}
    return CommandResult(
        False,
        f"PR #{pr_number} closing-keyword gate failure could not be repaired "
        f"({reason}); escalated to human",
        {
            "pr": pr_number,
            "issue": issue_number,
            "closing_keyword_autofix_failed": True,
            "label_error": label_error,
        },
    )
