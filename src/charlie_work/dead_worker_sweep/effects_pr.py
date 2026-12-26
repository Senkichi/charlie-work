from __future__ import annotations


from pathlib import Path
from typing import Any

from ..closing_reference import (
    ValidationResult,
    probe_closing_link,
    validate_closing_reference,
)
from ..config import (
    OrchestratorConfig,
)
from ..github import (
    GitHubLike,
    PR_CLOSING_ISSUES_FIELDS,
)
from ..instrumentation import log_event
from ..labels import apply_issue_labels
from ..local_work_park import park_unpublishable_work
from ..pr_create_retry import create_pr_with_retry
from ..state import (
    load_state,
    state_lock,
)
from ..worktree import (
    push_branch,
    resolve_base_branch_name,
    summarize_branch_work,
)
from ..salvage_superseded import check_salvage_superseded, salvage_skip_event_kind
from ..write_gate import WriteGate, require_write_gate


def _safe_repo_slug(gh: GitHubLike) -> str:
    try:
        return gh.name_with_owner()
    except Exception:
        return "?"


def _dispatching_repo_name(gh: GitHubLike, repo_root: Path) -> str:
    try:
        nwo = gh.name_with_owner()
        parts = nwo.rsplit("/", 1)
        return parts[1] if len(parts) == 2 else nwo
    except Exception:
        return repo_root.name


def _open_salvage_pr(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path | None,
    branch: str,
    base_ref: str,
    issue_number: int,
    active_labels: set[str],
    issue_labels: set[str],
    issue_title: str | None = None,
    source_description: str = "worker branch",
    state_file: Path | None = None,
    worker_outcome: dict[str, Any] | None = None,
) -> tuple[int | None, str | None, ValidationResult | None]:
    if repo_root is None:
        return None, "repo_root is required to open a salvage PR", None

    base_branch = resolve_base_branch_name(repo_root, base_ref)

    drafted_title: str | None = None
    drafted_body: str | None = None
    if isinstance(worker_outcome, dict):
        candidate_title = worker_outcome.get("pr_title")
        if isinstance(candidate_title, str) and candidate_title.strip():
            drafted_title = candidate_title.strip()
        candidate_body = worker_outcome.get("pr_body")
        if isinstance(candidate_body, str) and candidate_body.strip():
            drafted_body = candidate_body

    if drafted_title is not None:
        title = drafted_title
    else:
        title = (
            f"Salvaged work for #{issue_number}: {issue_title}"
            if issue_title
            else f"Salvaged work for issue #{issue_number}"
        )

    if drafted_body is not None:
        body = drafted_body
    else:
        body = (
            f"Closes #{issue_number}\n\nSalvaged by the orchestrator from a {source_description}."
        )
        summary = summarize_branch_work(
            repo_root,
            branch,
            base_branch,
            test_path_globs=config.test_adequacy.test_path_globs,
        )
        if summary:
            body = f"{body}\n\n{summary}"

    closing_ref = validate_closing_reference(body, issue_number, repo=_safe_repo_slug(gh), gh=gh)
    body = closing_ref.body
    if closing_ref.changed and state_file is not None:
        log_event(
            state_file,
            "pr_closing_ref_rewritten",
            {
                "issue_number": issue_number,
                "findings": list(closing_ref.findings),
                "source": source_description,
            },
        )

    retry_result = create_pr_with_retry(
        gh,
        head=branch,
        base=base_branch,
        title=title,
        body=body,
        max_retries=config.runtime.pr_create_retry_max_attempts,
        base_seconds=config.runtime.pr_create_retry_base_seconds,
    )
    pr_number = retry_result.pr_number
    if pr_number is None:
        return (
            None,
            retry_result.error or "gh pr create failed or returned no PR number",
            closing_ref,
        )

    if pr_number and state_file is not None:
        linked_numbers = probe_closing_link(
            gh, pr_number, issue_number, fields=PR_CLOSING_ISSUES_FIELDS
        )
        if linked_numbers is not None and issue_number not in linked_numbers:
            log_event(
                state_file,
                "pr_closing_ref_unlinked",
                {
                    "issue_number": issue_number,
                    "pr_number": pr_number,
                    "linked_issue_numbers": sorted(linked_numbers),
                },
            )

    # write-gate-exempt(issue=2226): ~15 callers and no write_gate param; dry-run suppression via falsy pr_number sentinel.
    label_result = apply_issue_labels(
        gh,
        config.labels,
        issue_number,
        add=(config.labels.pr_open,) if config.labels.pr_open not in issue_labels else (),
        remove=sorted(active_labels),
        to_state="pr_open",
        state_path=state_file if pr_number else None,
        repo=repo_root.name,
        pr_number=pr_number or None,
        cause="pr_salvage",
    )
    if not label_result.ok:
        return pr_number, "PR created but label write failed", closing_ref

    return pr_number, None, closing_ref


def _salvage_already_landed(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path,
    branch: str,
    base_ref: str,
    issue_number: int,
    issue: dict[str, Any] | None,
) -> tuple[bool, str | None]:
    return check_salvage_superseded(
        gh=gh,
        config=config,
        repo_root=repo_root,
        branch=branch,
        base_ref=base_ref,
        issue_number=issue_number,
        issue=issue,
    )


def _attempt_salvage(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path,
    worktree_path: Path,
    branch: str,
    base_ref: str,
    issue_number: int,
    active_labels: set[str],
    issue_labels: set[str],
    state_file: Path,
    failure_kind: str | None,
    issue_title: str | None = None,
    issue: dict[str, Any] | None = None,
    worker_outcome: dict[str, Any] | None = None,
    write_gate: WriteGate,
) -> tuple[bool, str | None]:
    write_gate = require_write_gate(write_gate)
    already_landed, skip_reason = _salvage_already_landed(
        gh=gh,
        config=config,
        repo_root=repo_root,
        branch=branch,
        base_ref=base_ref,
        issue_number=issue_number,
        issue=issue,
    )
    if already_landed:
        with state_lock(state_file):
            state = load_state(state_file)
            state = write_gate.append_event(
                state,
                salvage_skip_event_kind(
                    skip_reason
                ),  # event-consumer: audit-only -- kind resolves to one of two registered literals (salvage_skipped_already_landed / salvage_skipped_superseded), both in _LEVEL_BY_KIND; the actionable state mutation (worktree reap) happens in the caller, this event is the observable skip record (issue #1241)
                {
                    "issue_number": issue_number,
                    "failure_kind": failure_kind,
                    "reason": skip_reason,
                    "active_labels": sorted(active_labels),
                },
            )
            write_gate.save_state(state)
        return True, None

    parked = park_unpublishable_work(
        gh, config, repo_root, branch, issue_number, active_labels, failure_kind, write_gate
    )
    if parked is not None:
        return parked

    push_ok, push_error = push_branch(
        repo_root, branch, worktree_path=worktree_path, dry_run=write_gate.dry_run
    )
    if not push_ok:
        return False, push_error

    pr_number, pr_error, _closing_ref = _open_salvage_pr(
        gh=gh,
        config=config,
        repo_root=repo_root,
        branch=branch,
        base_ref=base_ref,
        issue_number=issue_number,
        active_labels=active_labels,
        issue_labels=issue_labels,
        issue_title=issue_title,
        source_description="completed-but-unpublished worker worktree",
        state_file=state_file,
        worker_outcome=worker_outcome,
    )
    if pr_number is None:
        return False, pr_error or "gh pr create failed or returned no PR number"

    with state_lock(state_file):
        state = load_state(state_file)
        state = write_gate.append_event(
            state,
            "session_salvaged",
            {
                "issue_number": issue_number,
                "failure_kind": failure_kind,
                "removed_labels": sorted(active_labels),
                "pr_number": pr_number,
                "label_write_ok": pr_error is None,
                "label_error": pr_error,
            },
        )
        write_gate.save_state(state)
    return True, pr_error


def _open_pr_for_orphaned_branch(
    *,
    gh: GitHubLike,
    config: OrchestratorConfig,
    repo_root: Path | None,
    branch: str,
    base_ref: str,
    issue_number: int,
    active_labels: set[str],
    issue_labels: set[str],
    issue_title: str | None = None,
    state_file: Path | None = None,
    worker_outcome: dict[str, Any] | None = None,
) -> tuple[int | None, str | None, ValidationResult | None]:
    return _open_salvage_pr(
        gh=gh,
        config=config,
        repo_root=repo_root,
        branch=branch,
        base_ref=base_ref,
        issue_number=issue_number,
        active_labels=active_labels,
        issue_labels=issue_labels,
        issue_title=issue_title,
        source_description="worker branch that could not open a PR",
        state_file=state_file,
        worker_outcome=worker_outcome,
    )
