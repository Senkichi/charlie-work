from __future__ import annotations

import ast
import builtins
import fnmatch
import logging
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from charlie_work.checks import (
    CheckSummary,
    classify_check_failures,
    classify_infra_failures,
    summarize_checks,
)
from charlie_work.issue_linking import linked_issue_number
from charlie_work.no_op_rework_body import (
    _body_rework_escape_warning,
    _trailer_exempt_escape_warning,
    no_op_escape_needs_pr_commits,  # noqa: F401  (deliberate re-export)
)
from charlie_work.safe_ref import require_valid_ref_name, require_valid_sha
from charlie_work.subprocess_runner import run_captured
from charlie_work.test_adequacy_exempt import (
    exempt_reason_for_pr,
    exempt_reason_from_commit_trailers,  # noqa: F401  (deliberate re-export)
)
from charlie_work.unified_diff import iter_diff_files  # noqa: F401  (deliberate re-export)

if TYPE_CHECKING:
    from charlie_work.config import OrchestratorConfig, TestAdequacyConfig

_BUILTIN_NAMES = frozenset(name for name in dir(builtins) if not name.startswith("_"))

logger = logging.getLogger(__name__)


_TESTS_OR_RATIONALE_RE = re.compile(
    r"\b(?:tests?|tested?|testing|verified?|verification|rationale|no tests because)\b",
    flags=re.IGNORECASE,
)

CONVENTIONAL_COMMIT_TYPES = frozenset(
    {"feat", "fix", "refactor", "docs", "test", "chore", "perf", "ci"}
)

_CONVENTIONAL_COMMIT_RE = re.compile(
    r"^(" + "|".join(sorted(CONVENTIONAL_COMMIT_TYPES)) + r")(\(|:|!)"
)

_LINE_EXTERNAL_API_RE = re.compile(
    r"""
    \bgh\s+api\b | \bcurl\b | \bwget\b
    | \brequests\.(?:get|post|put|delete|patch|head|options)\b
    | \bhttpx\.(?:get|post|put|delete|patch|head|options)\b
    | \burllib\.request\.(?:urlopen|Request)\b | \bhttp\.client\.
    | \baiohttp\.(?:ClientSession|request|get|post)\b
    | ["']gh["']\s*,\s*["']api["']
    """,
    re.IGNORECASE | re.VERBOSE,
)

_MULTILINE_API_CALL_RE = re.compile(
    r"""
    # gh.run(["api", ...]) or self.run(["api", ...]) or any <x>.run(["api", ...])
    # except subprocess.run, which is handled separately.
    (?:\w+)?(?<!subprocess)\.run\s*\([^)]*?\[\s*["']api["'][^)]*\)
    |
    # subprocess.run(["gh", "api", ...])
    subprocess\.run\s*\([^)]*?\[\s*["']gh["']\s*,\s*["']api["'][^)]*\)
    """,
    re.IGNORECASE | re.VERBOSE,
)

_REQUEST_CONSTRUCTION_RE = re.compile(
    r"\b(?:RestRequest(?:\.of)?|GraphQLRequest\.of|JsonRead|RunListRead|CliRequest)\s*\("
)

_FIXTURE_PATH_RE = re.compile(r"fixtures?[/\\]", re.IGNORECASE)

_LIVE_PAYLOAD_EVIDENCE_RE = re.compile(
    r"(?:"
    r"\bverbatim move from\s+\S+\.py:\d+|"
    r"\b(?:live payload|live call|transcript|fixture|captured|doc link|gh api|curl|wget)\b|"
    r"docs\.github\.com|api\.github\.com|https://docs\.|https://api\."
    r")",
    re.IGNORECASE,
)

_OVERSIZED_DIFF_THRESHOLD = 1500

JANITOR_PR_KEYS = frozenset(
    {
        "isDraft",
        "state",
        "mergeable",
        "isCrossRepository",
        "headRefName",
        "baseRefName",
        "body",
        "title",
        "additions",
        "deletions",
        "mergeStateStatus",
    }
)


@dataclass(frozen=True)
class JanitorVerdict:
    ok: bool
    failures: tuple[str, ...]
    warnings: tuple[str, ...]
    failed_required_checks: tuple[str, ...] = ()
    is_check_failure_block: bool = False
    rerun_run_ids: tuple[int, ...] = ()
    check_rerun_attempts: dict[str, Any] = field(default_factory=dict)
    is_infra_failure_block: bool = False
    infra_rerun_run_ids: tuple[int, ...] = ()
    infra_rerun_attempts: dict[str, Any] = field(default_factory=dict)
    infra_definitive_failed: tuple[str, ...] = ()
    infra_blocked_checks: tuple[str, ...] = ()
    is_infra_blocked_block: bool = False
    is_no_op_rework: bool = False
    no_op_check_skipped_stale_ci: bool = False
    is_draft: bool = False
    is_draft_only_block: bool = False
    missing_required_checks: tuple[str, ...] = ()
    is_missing_checks_only_block: bool = False
    has_failures_besides_missing_checks: bool = False


def _calculate_patch_id(diff: str) -> str:
    if not diff or not diff.strip() or "@@" not in diff:
        return ""

    result = run_captured(
        ["git", "patch-id", "--stable"],
        cwd=Path.cwd(),
        timeout_seconds=30,
        stdin=diff,
    )
    if not result.ok:
        return ""

    for line in result.stdout.splitlines():
        line = line.strip()
        if line:
            return line.split()[0]
    return ""


@dataclass(frozen=True)
class DiffContentSignature:
    changed_lines: tuple[str, ...]
    changed_files: frozenset[str]
    has_binary: bool = False


@dataclass(frozen=True)
class CarryForwardCheck:
    tier: str | None
    live_patch_id: str
    live_signature: DiffContentSignature

    @property
    def carry_forward(self) -> bool:
        return self.tier is not None


def _diff_content_signature(diff: str) -> DiffContentSignature:
    changed_lines: list[str] = []
    changed_files: set[str] = set()
    has_binary = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            _, sep, b_path = line[len("diff --git ") :].partition(" b/")
            if sep:
                changed_files.add(b_path)
            continue
        if line.startswith("Binary files ") or line.startswith("GIT binary patch"):
            has_binary = True
            continue
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("@@"):
            continue
        if line.startswith("+") or line.startswith("-"):
            changed_lines.append(line)
    return DiffContentSignature(
        changed_lines=tuple(changed_lines),
        changed_files=frozenset(changed_files),
        has_binary=has_binary,
    )


@dataclass(frozen=True)
class TestAdequacyFacts:
    __test__ = False

    added_product_loc: int
    added_test_loc: int
    assertion_count: int
    test_files_changed: int
    untested_product_files: tuple[str, ...]
    exempt: bool
    exempt_reason: str


@dataclass(frozen=True)
class TestAdequacyVerdict:
    __test__ = False

    ok: bool
    failures: tuple[str, ...]
    warnings: tuple[str, ...]
    facts: TestAdequacyFacts


def run_janitor(
    pr: dict[str, Any],
    checks: list[dict[str, Any]] | None,
    config: OrchestratorConfig,
    *,
    pr_state: dict[str, Any] | None = None,
    repo_root: Path | None = None,
    pr_diff: str | None = None,
    review_decision: Mapping[str, Any] | None = None,
    issue_labels: set[str] | None = None,
    pr_commits: Sequence[Mapping[str, Any]] | None = None,
) -> JanitorVerdict:
    failures: list[str] = []
    warnings: list[str] = []
    failed_required_checks: tuple[str, ...] = ()

    required = config.auto_merge.required_checks
    summary: CheckSummary | None = summarize_checks(checks, required) if required else None
    missing_required_checks: tuple[str, ...] = ()
    if summary is not None:
        failed_required_checks = summary.failed
        missing_required_checks = summary.missing

    is_draft = _check_draft(pr, failures)
    _check_state(pr, failures)
    _check_mergeable(pr, failures)
    pre_required_checks_len = len(failures)
    _check_required_checks(summary, failures, warnings)
    required_checks_added = len(failures) - pre_required_checks_len
    _check_linked_issue(pr, config, failures)
    _check_body(pr, config, failures)
    _check_title_conventional(pr, warnings)
    _check_diff_size(pr, warnings)
    _check_base_movement(pr, config, warnings)
    _check_human_merge_labels(config, issue_labels, warnings)

    if pr_diff is not None:
        _check_external_api_fixtures(pr, pr_diff, config, warnings)

    if pr_diff is not None and pr_diff.strip():
        warnings.extend(check_stub_tests(pr_diff, config.test_adequacy))

    is_no_op_rework = False
    no_op_check_skipped_stale_ci = (
        review_decision is not None
        and summary is not None
        and is_stale_ci_verdict(review_decision, summary)
    )
    if no_op_check_skipped_stale_ci:
        warnings.append(
            "No-op rework check skipped: recorded request_changes verdict is "
            "stale-CI (all findings cite required checks that are green now)"
        )
    elif repo_root is not None:
        is_no_op_rework = _check_no_op_rework(
            pr,
            pr_state,
            failures,
            warnings,
            repo_root,
            pr_diff,
            review_decision=review_decision,
            pr_commits=pr_commits,
            test_adequacy=config.test_adequacy,
        )

    is_check_failure_block = bool(failed_required_checks) and not failures

    is_missing_checks_only_block = (
        bool(missing_required_checks) and not failed_required_checks and len(failures) == 1
    )

    non_required_checks_failures = len(failures) - required_checks_added
    is_infra_failure_block = (
        summary is not None
        and bool(summary.infra_failed)
        and not failed_required_checks
        and not summary.missing
        and not summary.unavailable
        and not summary.infra_blocked
        and non_required_checks_failures == 0
    )
    infra_blocked_checks = summary.infra_blocked if summary is not None else ()
    is_infra_blocked_block = (
        summary is not None
        and bool(summary.infra_blocked)
        and not failed_required_checks
        and not summary.infra_failed
        and not summary.missing
        and not summary.unavailable
        and non_required_checks_failures == 0
    )

    rerun_run_ids: tuple[int, ...] = ()
    check_rerun_attempts: dict[str, Any] = {}
    infra_rerun_run_ids: tuple[int, ...] = ()
    infra_rerun_attempts: dict[str, Any] = {}
    infra_definitive_failed: tuple[str, ...] = ()
    if summary is not None:
        head_sha = str(pr.get("headRefOid") or "") or None
        debounce = classify_check_failures(
            checks,
            required,
            pr_state,
            head_sha,
            record_attempts=is_check_failure_block,
        )
        rerun_run_ids = debounce.rerun_run_ids
        check_rerun_attempts = debounce.check_rerun_attempts

        infra_debounce = classify_infra_failures(
            checks,
            required,
            pr_state,
            head_sha,
            record_attempts=is_infra_failure_block,
            attempt_cap=config.auto_merge.infra_rerun_attempt_cap,
        )
        infra_rerun_run_ids = infra_debounce.rerun_run_ids
        infra_rerun_attempts = infra_debounce.infra_rerun_attempts
        infra_definitive_failed = infra_debounce.definitive_failed
    has_failures_besides_missing_checks = len(failures) > (1 if missing_required_checks else 0)
    if failed_required_checks:
        failures.append(f"Required check(s) failed: {', '.join(failed_required_checks)}")

    is_draft_only_block = is_draft and len(failures) == 1

    return JanitorVerdict(
        ok=not failures,
        failures=tuple(failures),
        warnings=tuple(warnings),
        failed_required_checks=failed_required_checks,
        is_check_failure_block=is_check_failure_block,
        rerun_run_ids=rerun_run_ids,
        check_rerun_attempts=check_rerun_attempts,
        is_infra_failure_block=is_infra_failure_block,
        infra_rerun_run_ids=infra_rerun_run_ids,
        infra_rerun_attempts=infra_rerun_attempts,
        infra_definitive_failed=infra_definitive_failed,
        infra_blocked_checks=infra_blocked_checks,
        is_infra_blocked_block=is_infra_blocked_block,
        is_no_op_rework=is_no_op_rework,
        no_op_check_skipped_stale_ci=no_op_check_skipped_stale_ci,
        is_draft=is_draft,
        is_draft_only_block=is_draft_only_block,
        missing_required_checks=missing_required_checks,
        is_missing_checks_only_block=is_missing_checks_only_block,
        has_failures_besides_missing_checks=has_failures_besides_missing_checks,
    )


def _unwind_skipped_rerun_attempts(
    infra_rerun_attempts: dict[str, Any],
    head_key: str,
    skipped_run_ids: set[int],
) -> dict[str, Any]:
    if not skipped_run_ids or not head_key:
        return infra_rerun_attempts
    head_attempts = infra_rerun_attempts.get(head_key)
    if not isinstance(head_attempts, dict):
        return infra_rerun_attempts
    skipped = {str(run_id) for run_id in skipped_run_ids}
    unwound_head: dict[str, Any] = {}
    for name, name_attempts in head_attempts.items():
        if not isinstance(name_attempts, dict):
            unwound_head[name] = name_attempts
            continue
        counts = dict(name_attempts)
        for key in skipped:
            if key not in counts:
                continue
            try:
                remaining = int(counts[key]) - 1
            except (TypeError, ValueError):
                continue
            if remaining > 0:
                counts[key] = remaining
            else:
                del counts[key]
        if counts:
            unwound_head[name] = counts
    unwound = dict(infra_rerun_attempts)
    if unwound_head:
        unwound[head_key] = unwound_head
    else:
        unwound.pop(head_key, None)
    return unwound


def _check_draft(pr: dict[str, Any], failures: list[str]) -> bool:
    if "isDraft" not in pr:
        return False
    if bool(pr.get("isDraft")):
        failures.append("PR is a draft")
        return True
    return False


def _check_state(pr: dict[str, Any], failures: list[str]) -> None:
    if "state" not in pr:
        return
    state = str(pr.get("state") or "").upper()
    if state and state != "OPEN":
        failures.append(f"PR state is {state}, not OPEN")


def _check_mergeable(pr: dict[str, Any], failures: list[str]) -> None:
    if "mergeable" in pr and str(pr.get("mergeable") or "").upper() == "CONFLICTING":
        failures.append("PR has merge conflicts (mergeable=CONFLICTING)")
    if "mergeStateStatus" in pr and str(pr.get("mergeStateStatus") or "").upper() == "DIRTY":
        failures.append("PR has merge conflicts (mergeStateStatus=DIRTY)")


def _check_required_checks(
    summary: CheckSummary | None,
    failures: list[str],
    warnings: list[str],
) -> None:
    if summary is None or not summary.required:
        return
    if summary.unavailable:
        failures.append(f"Checks unavailable (gh failure): {', '.join(summary.unavailable)}")
    if summary.infra_failed:
        failures.append(
            f"CI never ran (infrastructure failure): {', '.join(summary.infra_failed)}"
        )
    if summary.infra_blocked:
        failures.append(
            f"Required check(s) infra-blocked (billing/runner outage): "
            f"{', '.join(summary.infra_blocked)}"
        )
    if summary.missing:
        failures.append(f"Required check(s) missing: {', '.join(summary.missing)}")
    if summary.pending:
        warnings.append(f"Required check(s) still pending: {', '.join(summary.pending)}")


def _check_linked_issue(
    pr: dict[str, Any], config: OrchestratorConfig, failures: list[str]
) -> None:
    if not config.review.require_issue_link:
        return
    if (
        linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=config.dispatch.branch_prefix,
        )
        is None
    ):
        failures.append("No linked issue found (branch name, title, or body)")


def _check_body(pr: dict[str, Any], config: OrchestratorConfig, failures: list[str]) -> None:
    if "body" not in pr:
        return
    body = str(pr.get("body") or "").strip()
    if not body:
        failures.append("PR body is empty")
        return
    if config.review.require_tests_or_rationale:
        if not _TESTS_OR_RATIONALE_RE.search(body):
            failures.append("PR body has no tests/verification/rationale mention")


def _check_title_conventional(pr: dict[str, Any], warnings: list[str]) -> None:
    if "title" not in pr:
        return
    title = str(pr.get("title") or "")
    if title and not _CONVENTIONAL_COMMIT_RE.match(title):
        warnings.append(
            "PR title is not conventional-commit shaped (see prompts/worker.md PR requirements)"
        )


def _check_diff_size(pr: dict[str, Any], warnings: list[str]) -> None:
    if "additions" not in pr or "deletions" not in pr:
        return
    additions = pr.get("additions")
    deletions = pr.get("deletions")
    if not isinstance(additions, int) or not isinstance(deletions, int):
        return
    total = additions + deletions
    if total > _OVERSIZED_DIFF_THRESHOLD:
        warnings.append(f"Oversized diff: {total} lines changed (additions+deletions)")


def _check_base_movement(
    pr: dict[str, Any], config: OrchestratorConfig, warnings: list[str]
) -> None:
    if pr.get("isCrossRepository"):
        return

    head = str(pr.get("headRefName") or "")
    if not head.startswith(config.dispatch.branch_prefix):
        return

    merge_status = pr.get("mergeStateStatus")
    if merge_status == "BEHIND":
        warnings.append("Base branch has moved since branch (mergeStateStatus=BEHIND)")


def _check_human_merge_labels(
    config: OrchestratorConfig,
    issue_labels: set[str] | None,
    warnings: list[str],
) -> None:
    if not config.dispatch.human_merge_labels or issue_labels is None:
        return
    present = sorted(set(config.dispatch.human_merge_labels) & issue_labels)
    if not present:
        return
    warnings.append(
        "Bound issue carries a human-merge label "
        f"({', '.join(present)}); fleet will not auto-merge this PR"
    )


def _check_external_api_fixtures(
    pr: dict[str, Any],
    pr_diff: str,
    config: OrchestratorConfig,
    warnings: list[str],
) -> None:
    body = str(pr.get("body") or "")
    if _LIVE_PAYLOAD_EVIDENCE_RE.search(body):
        return

    added_calls: list[str] = []
    fixture_added = False
    test_globs = config.test_adequacy.test_path_globs
    exempt_globs = config.test_adequacy.exempt_path_globs

    for filename, _is_new_file, hunk_lines in iter_diff_files(pr_diff):
        if any(fnmatch.fnmatch(filename, glob) for glob in exempt_globs):
            continue
        if _FIXTURE_PATH_RE.search(filename):
            fixture_added = True
            continue
        if any(fnmatch.fnmatch(filename, glob) for glob in test_globs):
            continue

        added_lines = [
            line[1:] for line in hunk_lines if line.startswith("+") and not line.startswith("+++")
        ]
        added_content = "\n".join(added_lines)

        multi_match = _MULTILINE_API_CALL_RE.search(added_content)
        if multi_match:
            added_calls.append(f"{_call_match_repr(multi_match)} in {filename}")
            continue

        for line in added_lines:
            line_match = _LINE_EXTERNAL_API_RE.search(line) or _REQUEST_CONSTRUCTION_RE.search(
                line
            )
            if line_match:
                added_calls.append(f"{_call_match_repr(line_match)} in {filename}")
                break

    if not added_calls:
        return

    if fixture_added:
        return

    warnings.append(
        "Diff adds external API/library call(s): "
        + ", ".join(added_calls[:3])
        + " with no test fixture sourced from a live payload or PR-body evidence. "
        "Add a fixture under tests/fixtures/ or include a live call transcript / doc link in the PR body."
        " A request moved unchanged is cleared by 'verbatim move from <path>.py:<line>' in the PR body."
    )


def _call_match_repr(match: re.Match) -> str:
    text = match.group(0)
    if "\n" in text:
        text = text.splitlines()[0].strip() + "..."
    text = text.strip()
    if len(text) > 80:
        text = text[:77] + "..."
    return text


def _check_no_op_rework(
    pr: dict[str, Any],
    pr_state: dict[str, Any] | None,
    failures: list[str],
    warnings: list[str],
    repo_root: Path,
    pr_diff: str | None = None,
    *,
    review_decision: Mapping[str, Any] | None = None,
    pr_commits: Sequence[Mapping[str, Any]] | None = None,
    test_adequacy: TestAdequacyConfig,
) -> bool:
    if not pr_state:
        return False

    decision = (review_decision or {}).get("decision")
    if decision != "request_changes":
        return False

    body_escape_warning = _body_rework_escape_warning(pr, pr_state, review_decision)
    if body_escape_warning is not None:
        warnings.append(body_escape_warning)
        return False

    trailer_escape_warning = _trailer_exempt_escape_warning(
        pr, pr_state, review_decision, pr_commits, test_adequacy
    )
    if trailer_escape_warning is not None:
        warnings.append(trailer_escape_warning)
        return False

    reviewed_patch_id = pr_state.get("reviewed_patch_id")
    if reviewed_patch_id and pr_diff is not None:
        current_patch_id = _calculate_patch_id(pr_diff)
        if current_patch_id == reviewed_patch_id:
            failure_msg = (
                f"PR diff unchanged since request_changes verdict (patch-id {current_patch_id[:12]}...) — "
                f"the rework produced no actual content changes"
            )

            head_ref = pr.get("headRefName")
            if head_ref:
                try:
                    validated_head_ref = require_valid_ref_name(
                        head_ref, context="_check_no_op_rework head_ref (patch-id)"
                    )
                    validated_base_ref = None
                    base_ref_raw = pr.get("baseRefName")
                    if base_ref_raw:
                        validated_base_ref = require_valid_ref_name(
                            base_ref_raw, context="_check_no_op_rework base_ref (patch-id)"
                        )
                    unpushed_info = _get_unpushed_commit_info(
                        validated_head_ref, repo_root, base_ref=validated_base_ref
                    )
                    if unpushed_info:
                        failure_msg += f"; {unpushed_info}"
                    else:
                        failure_msg += (
                            "; check the branch worktree for unpushed work before re-reviewing"
                        )
                except ValueError as exc:
                    warnings.append(str(exc))
                    failure_msg += (
                        "; check the branch worktree for unpushed work before re-reviewing"
                    )
            else:
                failure_msg += "; check the branch worktree for unpushed work before re-reviewing"

            failures.append(failure_msg)
            return True
        return False

    reviewed_head_sha = pr_state.get("reviewed_head_sha")
    if not reviewed_head_sha:
        return False

    current_head_sha = pr.get("headRefOid")
    if not current_head_sha:
        return False

    try:
        reviewed_head_sha = require_valid_sha(
            reviewed_head_sha, context="_check_no_op_rework reviewed_head_sha"
        )
        current_head_sha = require_valid_sha(
            current_head_sha, context="_check_no_op_rework current_head_sha"
        )
    except ValueError as exc:
        warnings.append(str(exc))
        return False

    if current_head_sha == reviewed_head_sha:
        failure_msg = (
            f"PR head unchanged since request_changes verdict ({reviewed_head_sha}) — "
            f"the rework produced no pushed commits"
        )

        head_ref = pr.get("headRefName")
        if head_ref:
            try:
                validated_head_ref = require_valid_ref_name(
                    head_ref, context="_check_no_op_rework head_ref (sha-match)"
                )
                validated_base_ref = None
                base_ref_raw = pr.get("baseRefName")
                if base_ref_raw:
                    validated_base_ref = require_valid_ref_name(
                        base_ref_raw, context="_check_no_op_rework base_ref (sha-match)"
                    )
                unpushed_info = _get_unpushed_commit_info(
                    validated_head_ref, repo_root, base_ref=validated_base_ref
                )
                if unpushed_info:
                    failure_msg += f"; {unpushed_info}"
                else:
                    failure_msg += (
                        "; check the branch worktree for unpushed work before re-reviewing"
                    )
            except ValueError as exc:
                warnings.append(str(exc))
                failure_msg += "; check the branch worktree for unpushed work before re-reviewing"
        else:
            failure_msg += "; check the branch worktree for unpushed work before re-reviewing"

        failures.append(failure_msg)
        return True

    head_ref = pr.get("headRefName")
    base_ref = pr.get("baseRefName")
    if not head_ref:
        return False

    _merge_only_warning = (
        f"Could not verify whether PR head advance ({reviewed_head_sha} → {current_head_sha}) "
        f"included non-merge commits; git fetch/rev-list failed. "
        f"If the advance was only base-update merges, this may be a no-op rework."
    )

    try:
        head_ref = require_valid_ref_name(
            head_ref, context="_check_no_op_rework head_ref (merge-only)"
        )
        if base_ref:
            base_ref = require_valid_ref_name(
                base_ref, context="_check_no_op_rework base_ref (merge-only)"
            )
    except ValueError as exc:
        warnings.append(str(exc))
        warnings.append(_merge_only_warning)
        return False

    fetch_refs = [head_ref]
    if base_ref:
        fetch_refs.append(base_ref)
    fetch_result = run_captured(
        ["git", "fetch", "origin"] + fetch_refs,
        cwd=repo_root,
        timeout_seconds=60,
    )
    if not fetch_result.ok:
        warnings.append(_merge_only_warning)
        return False
    rev_list_args = ["git", "rev-list", "--no-merges", "--count", current_head_sha]
    rev_list_args.append(f"^{reviewed_head_sha}")
    if base_ref:
        rev_list_args.append(f"^origin/{base_ref}")
    result = run_captured(
        rev_list_args,
        cwd=repo_root,
        timeout_seconds=60,
    )
    if not result.ok:
        warnings.append(_merge_only_warning)
        return False

    try:
        non_merge_count = int(result.stdout.strip())
    except ValueError:
        warnings.append(_merge_only_warning)
        return False

    if non_merge_count == 0:
        failure_msg = (
            f"PR head advanced only by merge commits since request_changes verdict ({reviewed_head_sha} → {current_head_sha}) — "
            f"the rework produced no real work (only base-update merges)"
        )

        unpushed_info = _get_unpushed_commit_info(head_ref, repo_root, base_ref=base_ref)
        if unpushed_info:
            failure_msg += f"; {unpushed_info}"
        else:
            failure_msg += "; check the branch worktree for unpushed work before re-reviewing"

        failures.append(failure_msg)
        return True
    return False


def required_check_citation_names(
    decision: Mapping[str, Any] | None,
    required: Sequence[str],
) -> tuple[str, ...] | None:
    if not decision or not required:
        return None
    if decision.get("decision") != "request_changes" or decision.get("escalated"):
        return None
    required_changes = decision.get("required_changes")
    if not isinstance(required_changes, list) or not required_changes:
        return None
    cited: list[str] = []
    for entry in required_changes:
        if not isinstance(entry, str):
            return None
        text = entry.lstrip()
        match = next((name for name in required if text.startswith(f"{name}:")), None)
        if match is None:
            return None
        cited.append(match)
    return tuple(cited)


def is_stale_ci_verdict(
    decision: Mapping[str, Any] | None,
    summary: CheckSummary | None,
) -> bool:
    if summary is None:
        return False
    if required_check_citation_names(decision, summary.required) is None:
        return False
    return summary.ready


def _get_unpushed_commit_info(
    branch: str,
    repo_root: Path,
    base_ref: str | None = None,
) -> str | None:
    result = run_captured(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo_root,
        timeout_seconds=60,
    )
    if not result.ok:
        return None

    worktree_path = None
    current_worktree = None
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            current_worktree = Path(line[len("worktree ") :].strip())
        elif line.startswith("branch ") and current_worktree:
            branch_line = line[len("branch ") :].strip()
            if branch_line.endswith(f"/{branch}") or branch_line == f"refs/heads/{branch}":
                worktree_path = current_worktree
                break

    if not worktree_path or not worktree_path.exists():
        return None

    rev_list_args = ["git", "rev-list", "--no-merges", "--count", "HEAD"]
    rev_list_args.append(f"^origin/{branch}")
    if base_ref:
        rev_list_args.append(f"^origin/{base_ref}")
    result = run_captured(
        rev_list_args,
        cwd=worktree_path,
        timeout_seconds=60,
    )
    if not result.ok:
        return None

    try:
        unpushed_count = int(result.stdout.strip())
    except ValueError:
        return None
    if unpushed_count > 0:
        return (
            f"worktree has {unpushed_count} unpushed commit(s); "
            f"run 'git push origin {branch}' from the worktree to push them"
        )

    return None


def check_test_adequacy(
    diff: str,
    pr: dict[str, Any],
    config: TestAdequacyConfig,
    commit_messages: Sequence[str] = (),
) -> TestAdequacyVerdict:
    default_facts = TestAdequacyFacts(
        added_product_loc=0,
        added_test_loc=0,
        assertion_count=0,
        test_files_changed=0,
        untested_product_files=(),
        exempt=False,
        exempt_reason="",
    )

    try:
        added_product_loc = 0
        added_test_loc = 0
        assertion_count = 0
        test_files_changed = 0
        untested_product_files: list[str] = []

        files_parsed = False
        for filename, is_new_file, hunk_lines in iter_diff_files(diff):
            files_parsed = True
            is_test = any(fnmatch.fnmatch(filename, glob) for glob in config.test_path_globs)
            is_exempt = any(fnmatch.fnmatch(filename, glob) for glob in config.exempt_path_globs)

            if is_test:
                test_files_changed += 1
            elif is_exempt:
                continue
            else:
                pass

            file_added_loc = 0
            for line in hunk_lines:
                if line.startswith("+") and not line.startswith("+++"):
                    stripped = line[1:].strip()
                    if stripped and not any(
                        stripped.startswith(prefix) for prefix in config.comment_prefixes
                    ):
                        file_added_loc += 1
                        if is_test:
                            if any(marker in line for marker in config.assertion_markers):
                                assertion_count += 1

            if is_test:
                added_test_loc += file_added_loc
            else:
                added_product_loc += file_added_loc
                if file_added_loc > 0:
                    untested_product_files.append(filename)

        if not files_parsed:
            if diff.strip() and "diff --git" in diff:
                return TestAdequacyVerdict(ok=True, failures=(), warnings=(), facts=default_facts)
            else:
                return TestAdequacyVerdict(
                    ok=True,
                    failures=(),
                    warnings=("diff unparseable — test-adequacy skipped",),
                    facts=default_facts,
                )

        exempt_reason = exempt_reason_for_pr(
            pr.get("body") or "", commit_messages, config.exempt_marker
        )
        exempt = bool(exempt_reason)

        facts = TestAdequacyFacts(
            added_product_loc=added_product_loc,
            added_test_loc=added_test_loc,
            assertion_count=assertion_count,
            test_files_changed=test_files_changed,
            untested_product_files=tuple(untested_product_files),
            exempt=exempt,
            exempt_reason=exempt_reason,
        )

        if exempt:
            return TestAdequacyVerdict(ok=True, failures=(), warnings=(), facts=facts)

        failures: list[str] = []
        warnings: list[str] = []

        if added_product_loc >= config.min_product_lines and test_files_changed == 0:
            failures.append(
                f"Product code changed ({added_product_loc} LOC added) but no test files changed. "
                f"Untested product files: {', '.join(untested_product_files)}. "
                f"Add tests or add a '{config.exempt_marker} <reason>' trailer to a commit "
                f"(an empty commit is fine) or to the PR body to exempt."
            )
            return TestAdequacyVerdict(
                ok=False, failures=tuple(failures), warnings=(), facts=facts
            )

        if (
            added_product_loc >= config.min_product_lines
            and test_files_changed > 0
            and assertion_count == 0
        ):
            if config.require_assertions:
                failures.append(
                    f"Test files changed ({test_files_changed}) but zero recognized assertions found. "
                    f"Configure assertion_markers for your assertion style or use '{config.exempt_marker} <reason>' to exempt."
                )
                return TestAdequacyVerdict(
                    ok=False, failures=tuple(failures), warnings=(), facts=facts
                )
            else:
                warnings.append(
                    f"Test files changed ({test_files_changed}) but zero recognized assertions found. "
                    f"Tests may be hollow (over-mocked, tautological, or using custom assertion helpers). "
                    f"Configure assertion_markers or set require_assertions=True to hard-fail this case."
                )

        return TestAdequacyVerdict(
            ok=True, failures=tuple(failures), warnings=tuple(warnings), facts=facts
        )

    except Exception:
        return TestAdequacyVerdict(
            ok=True,
            failures=(),
            warnings=("diff unparseable — test-adequacy skipped",),
            facts=default_facts,
        )


def check_stub_tests(diff: str, config: TestAdequacyConfig) -> tuple[str, ...]:
    warnings: list[str] = []
    try:
        product_modules: set[str] = set()
        test_files: list[tuple[str, list[str]]] = []
        for filename, _is_new_file, hunk_lines in iter_diff_files(diff):
            is_test = any(fnmatch.fnmatch(filename, glob) for glob in config.test_path_globs)
            is_exempt = any(fnmatch.fnmatch(filename, glob) for glob in config.exempt_path_globs)
            if is_test and not is_exempt:
                test_files.append((filename, hunk_lines))
            elif not is_exempt:
                product_modules.add(_module_from_path(filename))

        for filename, hunk_lines in test_files:
            source_lines, touched = _reconstruct_post_image(hunk_lines)
            source = "\n".join(source_lines)
            try:
                tree = ast.parse(source, filename=filename)
            except SyntaxError:
                continue
            test_defined_names = _collect_test_defined_names(tree)
            alias_map = _collect_import_aliases(tree)
            for node in ast.walk(tree):
                if isinstance(
                    node, (ast.FunctionDef, ast.AsyncFunctionDef)
                ) and node.name.startswith("test_"):
                    if node.lineno is None:
                        continue
                    end_lineno = node.end_lineno if node.end_lineno is not None else node.lineno
                    if not any(
                        0 < i <= len(touched) and touched[i - 1]
                        for i in range(node.lineno, end_lineno + 1)
                    ):
                        continue
                    if _body_is_only_pass_ellipsis_docstring(node):
                        warnings.append(
                            f"Stub test (FAIL): {filename}:{node.name} body is only pass/.../docstring"
                        )
                    if _assertion_is_constant(
                        node, alias_map, product_modules, test_defined_names
                    ):
                        warnings.append(
                            f"Stub test (assert-constant): {filename}:{node.name} assertion does not reference the module under test"
                        )
                    for keyword in _function_seam_keywords(node, config.stub_test_seam_keywords):
                        if not _body_calls_seam(node, keyword):
                            warnings.append(
                                f"Stub test (seam-name): {filename}:{node.name} name contains '{keyword}' but body never calls it"
                            )
    except Exception:
        warnings.append("diff unparseable — stub test checks skipped")
    return tuple(warnings)


_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _module_from_path(filename: str) -> str:
    path = filename
    if path.startswith("src/"):
        path = path[4:]
    if path.endswith(".py"):
        path = path[:-3]
    return path.replace("/", ".")


def _reconstruct_post_image(hunk_lines: list[str]) -> tuple[list[str], list[bool]]:
    source: list[str] = []
    touched: list[bool] = []
    new_index: int | None = None
    for line in hunk_lines:
        header = _HUNK_HEADER_RE.match(line)
        if header:
            new_index = int(header.group(1)) - 1
            continue
        if line.startswith("-"):
            if new_index is not None and new_index > 0:
                mark = new_index - 1
                if mark >= len(source):
                    source.extend([""] * (mark + 1 - len(source)))
                    touched.extend([False] * (mark + 1 - len(touched)))
                touched[mark] = True
            continue
        if line.startswith("+"):
            content = line[1:]
            is_touched = True
        elif line.startswith(" "):
            content = line[1:]
            is_touched = False
        else:
            continue
        if new_index is None:
            continue
        if new_index > len(source):
            source.extend([""] * (new_index - len(source)))
            touched.extend([False] * (new_index - len(touched)))
        if new_index < len(source):
            source[new_index] = content
            touched[new_index] = touched[new_index] or is_touched
        else:
            source.append(content)
            touched.append(is_touched)
        new_index += 1
    while source and source[-1] == "" and not touched[-1]:
        source.pop()
        touched.pop()
    return source, touched


def _collect_test_defined_names(tree: ast.AST) -> frozenset[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_names_in_target(target))
        elif isinstance(node, ast.AnnAssign):
            names.update(_names_in_target(node.target))
    return frozenset(names)


def _names_in_target(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [name for elt in target.elts for name in _names_in_target(elt)]
    return []


def _collect_import_aliases(tree: ast.AST) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname if alias.asname else alias.name.split(".")[0]
                aliases[local] = alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                continue
            module = node.module or ""
            for alias in node.names:
                if alias.name == "*":
                    continue
                local = alias.asname if alias.asname else alias.name
                aliases[local] = f"{module}.{alias.name}" if module else alias.name
    return aliases


def _collect_local_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    names: set[str] = set()
    for arg in node.args.args + node.args.posonlyargs + node.args.kwonlyargs:
        names.add(arg.arg)
    if node.args.vararg:
        names.add(node.args.vararg.arg)
    if node.args.kwarg:
        names.add(node.args.kwarg.arg)
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            names.add(child.id)
    return frozenset(names)


def _body_is_only_pass_ellipsis_docstring(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for stmt in node.body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            if isinstance(stmt.value.value, str) or stmt.value.value is ...:
                continue
        return False
    return True


def _assertion_is_constant(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    alias_map: dict[str, str],
    product_modules: set[str],
    test_defined_names: frozenset[str],
) -> bool:
    local_names = _collect_local_names(node)
    for child in ast.walk(node):
        if isinstance(child, ast.Assert):
            if _assert_expr_is_constant(
                child, alias_map, product_modules, local_names, test_defined_names
            ):
                return True
    return False


def _assert_expr_is_constant(
    assert_node: ast.Assert,
    alias_map: dict[str, str],
    product_modules: set[str],
    local_names: frozenset[str],
    test_defined_names: frozenset[str],
) -> bool:
    if any(isinstance(n, ast.Call) for n in ast.walk(assert_node.test)):
        return False
    parent_map: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(assert_node.test):
        for child in ast.iter_child_nodes(node):
            parent_map[child] = node
    has_name = False
    has_product = False
    has_non_trivial = False
    for node in ast.walk(assert_node.test):
        if isinstance(node, ast.Attribute):
            root, attrs = _attribute_root_and_attrs(node)
            if root is None or not isinstance(root, ast.Name):
                has_non_trivial = True
                continue
            if (
                root.id in local_names
                or root.id in test_defined_names
                or root.id in _BUILTIN_NAMES
            ):
                continue
            if root.id in alias_map:
                module = alias_map[root.id]
                for prefix in _attribute_prefixes(module, attrs):
                    if prefix in product_modules:
                        has_product = True
                        break
                else:
                    has_non_trivial = True
                continue
            has_non_trivial = True
            continue
        if isinstance(node, ast.Name):
            has_name = True
            parent = parent_map.get(node)
            if isinstance(parent, ast.Attribute) and parent.value is node:
                continue
            if (
                node.id in local_names
                or node.id in test_defined_names
                or node.id in _BUILTIN_NAMES
            ):
                continue
            if node.id in alias_map:
                if alias_map[node.id] in product_modules:
                    has_product = True
                else:
                    has_non_trivial = True
                continue
            has_non_trivial = True
    if has_product:
        return False
    if has_non_trivial:
        return True
    return not has_name


def _attribute_root_and_attrs(node: ast.Attribute) -> tuple[ast.Name | None, list[str]]:
    attrs: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Attribute):
        attrs.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        return current, attrs[::-1]
    return None, []


def _attribute_prefixes(alias_module: str, attrs: list[str]) -> Iterator[str]:
    module = alias_module
    yield module
    for attr in attrs:
        module = f"{module}.{attr}"
        yield module


def _function_seam_keywords(
    node: ast.FunctionDef | ast.AsyncFunctionDef, keywords: tuple[str, ...]
) -> tuple[str, ...]:
    funcname = node.name.lower()
    return tuple(kw for kw in keywords if kw in funcname)


def _body_calls_seam(node: ast.FunctionDef | ast.AsyncFunctionDef, keyword: str) -> bool:
    keyword = keyword.lower()
    for stmt in node.body:
        if (
            stmt is node.body[0]
            and isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        for child in ast.walk(stmt):
            if isinstance(child, ast.Name):
                if keyword in child.id.lower():
                    return True
            elif isinstance(child, ast.Attribute):
                if keyword in child.attr.lower():
                    return True
            elif isinstance(child, ast.Constant) and isinstance(child.value, str):
                if keyword in child.value.lower():
                    return True
    return False


def check_operator_containment(repo_root: Path, pr_diff: str, pr_number: int) -> tuple[str, ...]:
    warnings: list[str] = []

    result = run_captured(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=repo_root,
        timeout_seconds=60,
    )
    if not result.ok:
        return ()
    dirty_output = result.stdout.strip()

    result = run_captured(
        ["git", "status", "--porcelain", "-z"],
        cwd=repo_root,
        timeout_seconds=60,
    )
    all_status_output = result.stdout if result.ok else ""

    if not dirty_output and not all_status_output:
        return ()

    dirty_files: set[str] = set()
    untracked_files: set[str] = set()

    if all_status_output:
        records = all_status_output.split("\0")
        i = 0
        while i < len(records):
            record = records[i]
            if not record:
                i += 1
                continue
            if len(record) < 3:
                i += 1
                continue
            status = record[:2]
            rest_of_record = record[2:]
            if rest_of_record.startswith(" "):
                rest_of_record = rest_of_record[1:]

            if status.startswith(("R", "C")):
                filename = rest_of_record
                i += 2
            else:
                filename = rest_of_record
                i += 1

            if not filename:
                continue

            if status.startswith("?"):
                untracked_files.add(filename)
            else:
                dirty_files.add(filename)

    if not dirty_files and not untracked_files:
        return ()

    pr_file_hunks: dict[str, str] = {}
    pr_new_files: set[str] = set()

    for filename, is_new_file, hunk_lines in iter_diff_files(pr_diff):
        pr_file_hunks[filename] = "\n".join(hunk_lines)
        if is_new_file:
            pr_new_files.add(filename)

    leaked_files: list[str] = []
    unrelated_dirty_files: list[str] = []

    for dirty_file in dirty_files:
        file_path = repo_root / dirty_file
        if not file_path.exists():
            unrelated_dirty_files.append(dirty_file)
            continue

        if dirty_file not in pr_file_hunks:
            unrelated_dirty_files.append(dirty_file)
            continue

        result = run_captured(
            ["git", "diff", "HEAD", "--", dirty_file],
            cwd=repo_root,
            timeout_seconds=60,
        )
        if not result.ok:
            unrelated_dirty_files.append(dirty_file)
            continue
        working_tree_diff = result.stdout

        def normalize_diff(diff: str) -> str:
            lines = diff.splitlines()
            normalized = []
            for line in lines:
                if (
                    line.startswith("diff --git")
                    or line.startswith("index ")
                    or line.startswith("--- ")
                    or line.startswith("+++ ")
                ):
                    continue
                if line.startswith("\\"):
                    continue
                normalized.append(line)
            return "\n".join(normalized)

        pr_hunks_normalized = normalize_diff(pr_file_hunks[dirty_file])
        working_tree_hunks_normalized = normalize_diff(working_tree_diff)

        if working_tree_hunks_normalized == pr_hunks_normalized:
            leaked_files.append(dirty_file)
        else:
            unrelated_dirty_files.append(dirty_file)

    for untracked_file in untracked_files:
        if untracked_file in pr_new_files:
            leaked_files.append(untracked_file)

    if leaked_files:
        remediation = " ".join(f"git checkout -- {f}" for f in leaked_files)
        warnings.append(
            f"Containment leak detected: PR #{pr_number} edits leaked into operator checkout. "
            f"Files with byte-identical diff to PR: {', '.join(leaked_files)}. "
            f"Remediation: {remediation}"
        )

    if unrelated_dirty_files:
        warnings.append(
            f"Operator checkout has uncommitted changes (not a leak): {', '.join(unrelated_dirty_files)}. "
            f"This may be legitimate operator work or requires manual cleanup."
        )

    return tuple(warnings)
