from __future__ import annotations

import argparse

from .closing_keyword_gate import (
    exclude_base_reachable_commits,
    find_unexpected_closing_references,
)
from .github import CLOSING_KEYWORD_PR_FIELDS, defang_closing_keywords
from .issue_linking import linked_issue_number
from .command_result import CommandResult


def register_closing_keyword_check_subparser(
    subparsers: argparse._SubParsersAction,
) -> None:
    parser = subparsers.add_parser(
        "closing-keyword-check",
        help=(
            "CI gate (issue #790): fail if the PR body or any commit message "
            "contains an unnegated closing keyword (Closes/Fixes/Resolves #N) "
            "referencing an issue other than this PR's own declared target. "
            "GitHub's native auto-close-on-merge scans both surfaces with no "
            "negation awareness at all; this is a required PR check, not a "
            "label-transition helper."
        ),
    )
    parser.add_argument("--pr", type=int, required=True)


def run_closing_keyword_check_command(args: argparse.Namespace) -> CommandResult:
    from . import cli

    ctx = cli.bootstrap_command(args)

    pr = ctx.gh.pr_view(args.pr, fields=CLOSING_KEYWORD_PR_FIELDS)
    if not pr:
        return CommandResult(False, f"closing-keyword-check: could not fetch PR #{args.pr}", {})

    commits = ctx.gh.pr_commits(args.pr)
    if commits is None:
        return CommandResult(
            False, f"closing-keyword-check: could not fetch commits for PR #{args.pr}", {}
        )

    base_ref = pr.get("baseRefName")
    head_sha = pr.get("headRefOid")
    comparison = ctx.gh.compare(str(base_ref), str(head_sha)) if base_ref and head_sha else None
    merge_base_commit = comparison.get("merge_base_commit") if comparison else None
    merge_base_sha = merge_base_commit.get("sha") if isinstance(merge_base_commit, dict) else None
    if not isinstance(merge_base_sha, str) or not merge_base_sha:
        return CommandResult(
            False,
            f"closing-keyword-check: could not resolve live merge base for PR #{args.pr} "
            f"(baseRefName={base_ref!r}, headRefOid={head_sha!r})",
            {},
        )
    scanned_commits = exclude_base_reachable_commits(commits, merge_base_sha=merge_base_sha)
    commit_messages = [str((c.get("commit") or {}).get("message") or "") for c in scanned_commits]

    intended = linked_issue_number(
        pr,
        is_cross_repository=pr.get("isCrossRepository"),
        branch_prefix=ctx.config.dispatch.branch_prefix,
    )

    findings = find_unexpected_closing_references(
        pr_body=str(pr.get("body") or ""),
        commit_messages=commit_messages,
        intended_issue_number=intended,
    )

    data = {
        "pr": args.pr,
        "intended_issue_number": intended,
        "excluded_base_reachable_count": len(commits) - len(scanned_commits),
        "findings": [
            {
                "issue_number": finding.issue_number,
                "source": finding.source,
                "matched_text": finding.matched_text,
            }
            for finding in findings
        ],
    }

    if findings:
        lines = [
            f"  issue #{finding.issue_number} via {finding.source}: "
            f"{finding.matched_text!r} -> reword to {defang_closing_keywords(finding.matched_text)!r}"
            for finding in findings
        ]
        message = (
            f"closing-keyword-check: {len(findings)} unexpected closing reference(s) on "
            f"PR #{args.pr} (declared target: "
            f"{'#' + str(intended) if intended is not None else 'none resolved'})\n"
            + "\n".join(lines)
            + "\nGitHub will auto-close these issues on merge unless the wording above is "
            "changed to the suggested rewrite (or the reference is dropped entirely)."
        )
        return CommandResult(False, message, data)

    return CommandResult(
        True,
        f"closing-keyword-check: clean (PR #{args.pr}, declared target: "
        f"{'#' + str(intended) if intended is not None else 'none resolved'})",
        data,
    )
