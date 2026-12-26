from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from .atomic_write import write_text_atomic as _atomic_write_text
from .checks import _is_failing_run
from .closing_keyword_gate import (
    UnexpectedClosingReference,
    exclude_base_reachable_commits,
    find_unexpected_closing_references,
)
from .github import (
    CLOSING_KEYWORD_PR_FIELDS,
    GitHubError,
    defang_closing_keywords,
)
from .issue_linking import iter_unnegated_closing_keyword_matches, linked_issue_number

logger = logging.getLogger(__name__)

CLOSING_KEYWORD_STEP_PREFIX = "Closing-keyword gate"

MAX_AUTOFIX_ATTEMPTS_PER_HEAD = 2

SCAN_UNAVAILABLE_REASON = "scan_unavailable"


class AutofixOutcome(str, Enum):
    NOT_APPLICABLE = "not_applicable"
    FIXED = "fixed"
    HELD = "held"
    FAILED = "failed"


@dataclass(frozen=True)
class AutofixResult:
    outcome: AutofixOutcome
    reason: str = ""
    body_edited: bool = False
    rewritten: tuple[str, ...] = ()
    run_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class ClosingReferenceScan:
    intended: int | None
    body: str
    body_findings: tuple[UnexpectedClosingReference, ...]
    commit_findings: tuple[UnexpectedClosingReference, ...]


def rewrite_unexpected_body_references(body: str, *, intended: int) -> str:
    out: list[str] = []
    cursor = 0
    for match in iter_unnegated_closing_keyword_matches(body):
        if int(match.group(1)) == intended:
            continue
        out.append(body[cursor : match.start()])
        out.append(defang_closing_keywords(match.group(0)))
        cursor = match.end()
    out.append(body[cursor:])
    return "".join(out)


def failing_runs_are_closing_keyword_gate_only(
    checks: Sequence[Mapping[str, Any]] | None,
    failed_check_names: Sequence[str],
    fetch_job: Callable[[int], dict[str, Any] | None],
) -> tuple[int, ...] | None:
    run_ids: set[int] = set()
    verified = 0
    for check in checks or ():
        if check.get("name") not in failed_check_names or not _is_failing_run(dict(check)):
            continue
        job_id = check.get("databaseId")
        run_id = check.get("runId")
        if not isinstance(job_id, int) or not isinstance(run_id, int):
            return None
        job = fetch_job(job_id)
        steps = job.get("steps") if isinstance(job, dict) else None
        if not isinstance(steps, list):
            return None
        failed = [
            str(step.get("name") or "")
            for step in steps
            if isinstance(step, dict) and str(step.get("conclusion") or "").lower() == "failure"
        ]
        if len(failed) != 1 or not failed[0].startswith(CLOSING_KEYWORD_STEP_PREFIX):
            return None
        run_ids.add(run_id)
        verified += 1
    return tuple(sorted(run_ids)) if verified else None


def scan_pr_closing_references(
    gh: Any, pr_number: int, *, branch_prefix: str
) -> ClosingReferenceScan | None:
    pr = gh.pr_view(pr_number, fields=CLOSING_KEYWORD_PR_FIELDS)
    commits = gh.pr_commits(pr_number)
    if not pr or commits is None:
        return None
    base_ref, head_sha = pr.get("baseRefName"), pr.get("headRefOid")
    comparison = gh.compare(str(base_ref), str(head_sha)) if base_ref and head_sha else None
    merge_base = comparison.get("merge_base_commit") if comparison else None
    merge_base_sha = merge_base.get("sha") if isinstance(merge_base, dict) else None
    if not isinstance(merge_base_sha, str) or not merge_base_sha:
        return None
    scanned = exclude_base_reachable_commits(commits, merge_base_sha=merge_base_sha)
    intended = linked_issue_number(
        pr, is_cross_repository=pr.get("isCrossRepository"), branch_prefix=branch_prefix
    )
    findings = find_unexpected_closing_references(
        pr_body=str(pr.get("body") or ""),
        commit_messages=[str((c.get("commit") or {}).get("message") or "") for c in scanned],
        intended_issue_number=intended,
    )
    return ClosingReferenceScan(
        intended=intended,
        body=str(pr.get("body") or ""),
        body_findings=tuple(f for f in findings if f.source == "pr body"),
        commit_findings=tuple(f for f in findings if f.source != "pr body"),
    )


def _write_text_atomic(path: Path, text: str) -> None:
    _atomic_write_text(path, text)


def autofix_closing_keyword_pr_body(
    gh: Any,
    *,
    pr_number: int,
    issue_number: int,
    run_ids: Sequence[int],
    branch_prefix: str,
    body_path: Path,
    rerun_already_running: Callable[[str], bool],
) -> AutofixResult:
    try:
        scan = scan_pr_closing_references(gh, pr_number, branch_prefix=branch_prefix)
    except GitHubError as exc:
        logger.warning("closing-keyword autofix: scan fetch failed for #%s: %s", pr_number, exc)
        scan = None
    if scan is None:
        return AutofixResult(AutofixOutcome.HELD, SCAN_UNAVAILABLE_REASON)
    if scan.commit_findings:
        return AutofixResult(AutofixOutcome.NOT_APPLICABLE, "commit_message_finding")
    if scan.intended is None and scan.body_findings:
        return AutofixResult(AutofixOutcome.FAILED, "no_declared_target")
    if scan.body_findings and scan.intended != issue_number:
        return AutofixResult(AutofixOutcome.FAILED, "declared_target_mismatch")

    rewritten = tuple(f.matched_text for f in scan.body_findings)
    if scan.body_findings:
        assert scan.intended is not None
        new_body = rewrite_unexpected_body_references(scan.body, intended=scan.intended)
        try:
            _write_text_atomic(body_path, new_body)
            gh.pr_edit(pr_number, body_path)
        except (GitHubError, OSError) as exc:
            logger.warning("closing-keyword autofix: body edit failed for #%s: %s", pr_number, exc)
            return AutofixResult(AutofixOutcome.FAILED, f"body_edit_failed: {exc}")

    errors: list[str] = []
    triggered: list[int] = []
    for run_id in run_ids:
        result = gh.workflow_run_command(run_id, "rerun_failed")
        if result.ok:
            triggered.append(run_id)
        else:
            errors.append(result.error or f"gh run rerun {run_id} exited {result.returncode}")
    edited = bool(scan.body_findings)
    if errors and not triggered and all(rerun_already_running(e) for e in errors):
        return AutofixResult(AutofixOutcome.HELD, errors[0], edited, rewritten)
    if errors:
        return AutofixResult(
            AutofixOutcome.FAILED, "rerun_failed: " + "; ".join(errors), edited, rewritten
        )
    return AutofixResult(AutofixOutcome.FIXED, "", edited, rewritten, tuple(triggered))
