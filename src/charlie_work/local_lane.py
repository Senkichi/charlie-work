"""Local (no-remote) review + merge lane primitives (issue #1844).

A ``LocalFileGitHub`` repo has no GitHub PR objects, no CI backend, and no
``gh`` CLI. This module holds the git-only building blocks the orchestrator's
local lane drives: reading a branch's head, diffing a parked branch against
the local base, running the full test suite inside the branch worktree, and
finally advancing the base branch (fast-forward when possible, ``--no-ff``
otherwise) once review + suite both pass.

Everything here is remote-free by construction: only local git plumbing is
used, so none of these helpers can accidentally reach for a remote that does
not exist. The orchestration-side state machine that calls these lives in
``orchestration/local_lanes.py`` -- this module deliberately carries no
``OrchestratorApp`` dependencies so it stays a pure, testable leaf.

Local review records reuse ``state["prs"]`` keyed by issue number with a
``"local": True`` marker (:func:`is_local_pr_record`), so the existing
decision-file/rework machinery operates on them unchanged while every
remote-only consumer can tell them apart.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import git_probes
from .prompt_test_command import PYTEST_FLAGS, derive_pytest_runner
from .subprocess_runner import RunResult, command_failure_message, run_captured
from .worktree import (
    list_worktrees,
    managed_worktree_path_for_branch,
    remove_worktree,
)

# Generous bound for a full-suite run inside a branch worktree. The suite
# failing is an ordinary outcome (routes to rework); the suite *hanging* must
# not stall the loop pass forever.
SUITE_TIMEOUT_SECONDS = 3600

# Temporary-worktree prefix for the non-fast-forward merge path. The worktree
# is created under ``worktrees_dir``, merged, and removed in the same call.
_MERGE_WORKTREE_PREFIX = "local-merge"

# Bound for ordinary git plumbing calls (rev-parse, diff, merge, worktree).
# These are local and fast; the bound exists so a wedged git process cannot
# stall the loop pass forever.
GIT_OP_TIMEOUT_SECONDS = 120


def _run_captured_late(command: list[str], **kwargs: Any) -> RunResult:
    return run_captured(command, **kwargs)  # looked up in this module at call time


_GIT = git_probes.GitExec(run=_run_captured_late, local_seconds=GIT_OP_TIMEOUT_SECONDS)


# The adopted record's status between creation and its first packet commit
# (orchestration/local_lanes.py writes and reads it; ``unescalate`` re-arms a
# stranded lane record back to it). Kept here -- next to the record
# predicates below -- rather than in the delegate module so any consumer of
# the record vocabulary can import it without pulling in the orchestration
# package.
LOCAL_PENDING_STATUS = "local_pending"


def is_local_pr_record(entry: Any) -> bool:
    """Whether a ``state["prs"]`` entry belongs to the local (no-remote) lane.

    Local records are keyed by issue number (there is no PR number to use) and
    carry ``"local": True``. Remote-only consumers that would otherwise call
    ``pr_view``/``pr_diff``/``pr_checks`` on the record use this predicate to
    skip them; the local lane uses it to select its own records.
    """
    return isinstance(entry, dict) and bool(entry.get("local"))


def local_pr_records(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """All ``state["prs"]`` entries carrying the local marker, keyed by str number."""
    return {
        key: entry for key, entry in (state.get("prs") or {}).items() if is_local_pr_record(entry)
    }


def branch_head_sha(repo_root: Path, branch: str) -> str | None:
    """Resolve ``refs/heads/<branch>`` to a commit SHA, or None when absent."""
    tip = git_probes.ref_tip(repo_root, f"refs/heads/{branch}", via=_GIT)
    return tip.sha if tip.present else None


def probe_branch_ref(repo_root: Path, branch: str) -> tuple[bool | None, str | None]:
    """``git show-ref --verify --quiet`` for ``refs/heads/<branch>``.

    Tri-state probe WITH the failure detail attached: ``(exists, None)`` is
    the determinate answer -- True when the ref resolves (rc 0), False when
    it does not (rc 1 -- a determinate "no branch" answer: there is nothing
    committed under that name to salvage). ``(None, detail)`` means the
    probe itself failed -- spawn error, timeout, or a git-level error
    (exit >= 2/128) -- so existence is inconclusive and ``detail`` carries
    git's stderr (or the spawn/timeout error) for the caller's escalation
    reason. A caller distinguishing "no work" from "could not tell" needs
    the third state; ``branch_head_sha``'s flat ``None`` conflates
    absent-with-failed (issue #1971).
    """
    command = ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
    result = run_captured(
        command,
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if result.returncode is None or result.returncode not in (0, 1):
        return None, command_failure_message(command, result, "ref probe failed")
    return result.returncode == 0, None


def resolve_ref_sha(repo_root: Path, ref: str) -> str | None:
    """Resolve any revision expression (branch, tag, ``HEAD``) to a commit SHA.

    Unlike ``branch_head_sha`` the ref is not prefixed with ``refs/heads/`` --
    the merge gate's base can be a branch name or the ``HEAD`` fallback, and
    both need a stable SHA for the post-suite base-moved check.
    """
    if not ref:
        return None
    result = run_captured(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    sha = result.stdout.strip() if result.ok else ""
    return sha or None


def resolve_ref_sha_pair(
    repo_root: Path, first: str, second: str
) -> tuple[str | None, str | None]:
    """Resolve two revision expressions in one rev-parse, with exact-probe fallback."""
    result = run_captured(
        ["git", "rev-parse", f"{first}^{{commit}}", f"{second}^{{commit}}"],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    lines = result.stdout.splitlines()
    if result.ok and len(lines) == 2 and all(line.strip() for line in lines):
        return lines[0].strip(), lines[1].strip()
    return resolve_ref_sha(repo_root, first), resolve_ref_sha(repo_root, second)


def local_base_branch(repo_root: Path) -> str | None:
    """The branch the main worktree currently has checked out, or None detached.

    A no-remote repo's "base" is whatever the main worktree sits on --
    typically ``main``. When HEAD is detached there is no branch to advance,
    so the caller treats None as "no base" and skips/defers rather than
    guessing.
    """
    result = run_captured(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    name = result.stdout.strip() if result.ok else ""
    return name or None


def branch_diff_result(
    repo_root: Path, base_ref: str, branch: str
) -> tuple[str | None, str | None]:
    """``git diff <base_ref>...<branch>`` with the failure detail attached.

    Returns ``(diff_text, None)`` on success -- an empty string is a
    legitimate "no content delta" answer -- and ``(None, detail)`` on
    failure, where ``detail`` prefers git's stderr over the generic
    exit-code message so a lane escalating on a deterministic failure
    (missing ref, no merge base) can carry the actual reason instead of
    wedging silently (issue #1971).
    """
    command = ["git", "diff", f"{base_ref}...{branch}"]
    result = run_captured(
        command,
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return None, command_failure_message(command, result, "diff failed")
    return result.stdout, None


def branch_diff(repo_root: Path, base_ref: str, branch: str) -> str | None:
    """``git diff <base_ref>...<branch>`` -- the three-dot branch diff.

    Returns the diff text, or None when git reports an error (missing ref,
    no merge base). An empty string is a legitimate result (branch has no
    content delta vs. base) and is returned as-is -- callers decide whether an
    empty diff is dispatchable.
    """
    return branch_diff_result(repo_root, base_ref, branch)[0]


def is_ancestor(repo_root: Path, ancestor: str, descendant: str) -> bool:
    """``git merge-base --is-ancestor`` -- True when ancestor is contained in descendant."""
    return git_probes.is_ancestor(repo_root, ancestor, descendant, via=_GIT).yes


def is_patch_equivalent(repo_root: Path, tip: str, base: str = "HEAD") -> bool:
    """``git cherry <base> <tip>`` -- True when every patch on ``tip`` is already on ``base``.

    Each output line is ``+ <sha>`` (the commit's patch-id has no
    counterpart upstream of ``base``) or ``- <sha>`` (an equivalent patch
    is already there), so ``tip`` counts as landed iff the command succeeds
    and no line starts with ``+``. Empty output -- ``tip`` has no commits
    beyond ``base`` at all -- also counts as landed.

    This is the rebase/cherry-pick landing shape that ``is_ancestor`` cannot
    see (issue #1967): landing rewrote the work into new commit objects, so
    the original tip is never an ancestor of ``base`` even though every one
    of its patches is. A failed ``git cherry`` returns False so callers keep
    their conservative verdict.

    Limitation: patch-id equivalence is per-commit. A squash-merge collapses
    the branch's commits into one new commit whose patch-id matches none of
    the originals, so work landed by squash still reports ``+``/unlanded.
    """
    result = run_captured(
        ["git", "cherry", base, tip],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return False
    return not any(line.startswith("+") for line in result.stdout.splitlines())


def worker_branch_heads(repo_root: Path, branch_prefix: str, issue_number: int) -> dict[str, str]:
    """Live ``{branch_prefix}-<issue_number>[-*]`` local branches -> tip SHAs.

    The worker branch convention is ``{branch_prefix}-<n>-<slug>`` (the bare
    ``-{n}`` ref is included for pre-slug names). Only resolvable tips are
    returned: a branch deleted after its merge is indistinguishable at the
    ref level from "never dispatched", which is exactly what a caller gating
    on unmerged work wants -- demanding the ref would report unlanded work
    for the default lane's own merged-and-cleaned-up end state.
    """
    result = run_captured(
        [
            "git",
            "for-each-ref",
            "--format=%(objectname) %(refname:short)",
            f"refs/heads/{branch_prefix}-{issue_number}",
            f"refs/heads/{branch_prefix}-{issue_number}-*",
        ],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return {}
    heads: dict[str, str] = {}
    for line in result.stdout.splitlines():
        sha, _, name = line.partition(" ")
        if sha.strip() and name.strip():
            heads[name.strip()] = sha.strip()
    return heads


def worktree_for_branch(repo_root: Path, branch: str) -> Path | None:
    """The worktree path that has ``branch`` checked out, if any."""
    want = f"refs/heads/{branch}"
    for entry in list_worktrees(repo_root):
        if entry.get("branch") == want:
            return entry["worktree"]
    return None


def ensure_branch_worktree(repo_root: Path, branch: str, worktrees_dir: Path) -> Path | None:
    """Return the worktree serving ``branch``, creating one when missing.

    A merge-gate pass can legitimately find no worktree (the worker's was
    already reclaimed, or the issue predates worktree tracking). A plain
    ``git worktree add <path> <branch>`` attaches the existing branch --
    deliberately not ``create_worktree``'s fresh-branch path, which would
    refuse or reset the branch we are about to merge.
    """
    existing = worktree_for_branch(repo_root, branch)
    if existing is not None:
        return existing
    target = managed_worktree_path_for_branch(branch, worktrees_dir)
    result = run_captured(
        ["git", "worktree", "add", str(target), branch],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return None
    # Re-read the path from git's own registry rather than trusting `target`
    # verbatim: git can canonicalize the path it was given (e.g. resolving an
    # 8.3 short-name component such as Windows CI's `RUNNER~1` temp dir to its
    # long form) when it records the worktree. Returning git's own value here
    # keeps this branch in agreement with the `existing` early-return above --
    # the same branch never yields two different-but-equal-on-disk Path
    # objects depending on whether the worktree was just created or reused.
    return worktree_for_branch(repo_root, branch) or target


def suite_command_argv(configured_runner: str, repo_root: Path) -> list[str] | None:
    """Resolve the full-suite argv for the local merge gate.

    Same resolution as the worker prompt's test command (config override,
    else derived from the consumer's pyproject.toml) so the gate runs exactly
    what the templates tell workers to run. Returns None when nothing is
    resolvable -- the caller treats that as an escalation-worthy config gap,
    never as "suite passed".
    """
    runner = configured_runner.strip() or derive_pytest_runner(repo_root)
    if not runner:
        return None
    return shlex.split(runner) + shlex.split(PYTEST_FLAGS)


@dataclass(frozen=True)
class LocalSuiteResult:
    """Outcome of running the full test suite in a branch worktree."""

    ok: bool
    argv: tuple[str, ...]
    returncode: int | None
    # Bounded tail of combined stdout+stderr for the rework brief / event
    # payload. Never the full log -- suites can emit megabytes.
    tail: str


def run_full_suite(
    worktree_path: Path,
    argv: list[str],
    *,
    timeout_seconds: int = SUITE_TIMEOUT_SECONDS,
) -> LocalSuiteResult:
    """Run ``argv`` in ``worktree_path`` and report pass/fail as a value."""
    result = run_captured(list(argv), cwd=worktree_path, timeout_seconds=timeout_seconds)
    combined = (
        (result.stdout or "")
        + ("\n" if result.stdout and result.stderr else "")
        + (result.stderr or "")
    )
    if result.error:
        combined = f"{combined}\n{result.error}".strip()
    return LocalSuiteResult(
        ok=result.ok,
        argv=tuple(argv),
        returncode=result.returncode,
        tail=combined[-4000:],
    )


def _conflicted_paths(worktree_path: Path) -> tuple[str, ...]:
    result = run_captured(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=worktree_path,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return ()
    return tuple(sorted(line.strip() for line in result.stdout.splitlines() if line.strip()))


def _abort_merge(worktree_path: Path) -> None:
    run_captured(
        ["git", "merge", "--abort"],
        cwd=worktree_path,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )


@dataclass(frozen=True)
class LocalMergeOutcome:
    """Result of merging a reviewed branch into the local base branch."""

    # "merged" -- base now contains the branch head (ff or --no-ff).
    # "already" -- base already contained the branch head; nothing to do.
    # "conflict" -- the merge conflicted and was aborted; routes to rework.
    # "deferred" -- base checkout is dirty / merge target unsafe this pass;
    #               retry next pass (not a rework -- nothing is wrong yet).
    # "error" -- a git failure that is neither conflict nor deferral; the
    #            caller escalates.
    status: str
    fast_forward: bool
    merged_sha: str | None
    detail: str
    conflicted_paths: tuple[str, ...] = field(default_factory=tuple)


def _branch_head_sha_pair(
    repo_root: Path, first: str, second: str
) -> tuple[str | None, str | None]:
    """Resolve two branch tips in one rev-parse, falling back to the single probes.

    Plain multi-revision ``git rev-parse`` has no per-ref failure channel: one
    bad revision fails the whole child. The batched read is therefore only the
    fast path; any nonzero exit or surprising output uses the exact probes it
    replaces, preserving their missing/invalid-ref answers.
    """
    first_ref = f"refs/heads/{first}"
    second_ref = f"refs/heads/{second}"
    resolved_first, resolved_second = resolve_ref_sha_pair(repo_root, first_ref, second_ref)
    if resolved_first is not None and resolved_second is not None:
        return resolved_first, resolved_second
    return branch_head_sha(repo_root, first), branch_head_sha(repo_root, second)


def _ancestor_directions(repo_root: Path, head: str, base_sha: str) -> tuple[bool, bool]:
    """``(head in base, base in head)`` from one symmetric-difference count.

    ``rev-list --left-right --count`` counts the commits reachable only from
    ``head`` and only from ``base_sha`` in one child. Zero on the left means
    base contains head; zero on the right means head contains base. A failed
    read answers both False, the same conservative verdict the two
    ``--is-ancestor`` probes produced.
    """
    result = run_captured(
        ["git", "rev-list", "--left-right", "--count", f"{head}...{base_sha}"],
        cwd=repo_root,
        timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
    )
    parts = result.stdout.split() if result.ok else []
    if len(parts) != 2:
        return False, False
    try:
        head_only, base_only = int(parts[0]), int(parts[1])
    except ValueError:
        return False, False
    return head_only == 0, base_only == 0


def merge_branch_into_base(
    repo_root: Path,
    base_branch: str,
    branch: str,
    *,
    worktrees_dir: Path,
) -> LocalMergeOutcome:
    """Advance ``base_branch`` to contain ``branch``, without an operator.

    The caller has already merged the base INTO the branch and run the suite
    there, so the common case is a fast-forward. When the base moved between
    the sync-merge and this call, a ``--no-ff`` merge commits the same
    integration in a temporary worktree (or the base's own checkout when one
    exists and is clean).

    Fast-forward updates the ref via ``git merge --ff-only`` inside the base
    checkout when one exists, else ``git update-ref`` directly -- both are
    atomic against a racing push of the base (the ref moves only if it still
    points where we resolved it).
    """
    head, base_sha = _branch_head_sha_pair(repo_root, branch, base_branch)
    if head is None:
        return LocalMergeOutcome(
            status="error",
            fast_forward=False,
            merged_sha=None,
            detail=f"branch {branch!r} does not resolve to a commit",
        )
    if base_sha is None:
        return LocalMergeOutcome(
            status="error",
            fast_forward=False,
            merged_sha=None,
            detail=f"base branch {base_branch!r} does not resolve to a commit",
        )
    head_contained, fast_forward = _ancestor_directions(repo_root, head, base_sha)
    if head_contained:
        return LocalMergeOutcome(
            status="already",
            fast_forward=False,
            merged_sha=base_sha,
            detail=f"base {base_branch!r} already contains {branch!r} head {head[:12]}",
        )
    base_wt = worktree_for_branch(repo_root, base_branch)

    if fast_forward:
        if base_wt is not None:
            # No "any dirt -> defer" pre-check: a local repo's main checkout
            # legitimately carries unrelated WIP/untracked files, and refusing
            # on those would deadlock the lane. ``git merge --ff-only`` is
            # itself the precise guard -- it fails only when the update would
            # overwrite locally-dirty paths, which IS a deferral.
            result = run_captured(
                ["git", "merge", "--ff-only", head],
                cwd=base_wt,
                timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
            )
            if not result.ok:
                return LocalMergeOutcome(
                    status="deferred",
                    fast_forward=True,
                    merged_sha=None,
                    detail=(
                        f"git merge --ff-only into dirty/racing base checkout "
                        f"failed: {result.stderr or result.error}; retry next pass"
                    ),
                )
        else:
            # Base not checked out anywhere: move the ref atomically. The old
            # value guard means a concurrent advance wins instead of being
            # overwritten.
            result = run_captured(
                ["git", "update-ref", f"refs/heads/{base_branch}", head, base_sha],
                cwd=repo_root,
                timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
            )
            if not result.ok:
                return LocalMergeOutcome(
                    status="deferred",
                    fast_forward=True,
                    merged_sha=None,
                    detail=(
                        f"update-ref for {base_branch!r} raced or failed: "
                        f"{result.stderr or result.error}; retry next pass"
                    ),
                )
        return LocalMergeOutcome(
            status="merged",
            fast_forward=True,
            merged_sha=head,
            detail=f"fast-forwarded {base_branch!r} to {head[:12]}",
        )

    # Non-fast-forward: needs a real merge commit in a checkout of the base.
    # Same no-pre-check rule as the fast-forward path: git merge refuses to
    # run over locally-dirty paths it would touch, so a dirty-but-unrelated
    # base checkout still merges and a dirty-and-overlapping one surfaces as
    # a merge failure we classify below (conflicted paths -> conflict, none
    # -> deferred).
    if base_wt is not None:
        merge_wt = base_wt
        remove_after = False
    else:
        merge_wt = worktrees_dir / f"{_MERGE_WORKTREE_PREFIX}-{base_branch}-{head[:12]}"
        add = run_captured(
            ["git", "worktree", "add", str(merge_wt), base_branch],
            cwd=repo_root,
            timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
        )
        if not add.ok:
            return LocalMergeOutcome(
                status="error",
                fast_forward=False,
                merged_sha=None,
                detail=(f"git worktree add for merge failed: {add.stderr or add.error}"),
            )
        remove_after = True
    try:
        result = run_captured(
            ["git", "merge", "--no-ff", "--no-edit", branch],
            cwd=merge_wt,
            timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
        )
        if result.ok:
            merged_sha_result = run_captured(
                ["git", "rev-parse", "HEAD"],
                cwd=merge_wt,
                timeout_seconds=GIT_OP_TIMEOUT_SECONDS,
            )
            merged_sha = merged_sha_result.stdout.strip() if merged_sha_result.ok else None
            return LocalMergeOutcome(
                status="merged",
                fast_forward=False,
                merged_sha=merged_sha,
                detail=f"merged {branch!r} into {base_branch!r} (--no-ff)",
            )
        conflicted = _conflicted_paths(merge_wt)
        _abort_merge(merge_wt)
        if not conflicted:
            # Merge refused before starting (dirty paths it would touch, or a
            # racing ref) rather than mid-merge -- nothing to rework, retry.
            return LocalMergeOutcome(
                status="deferred",
                fast_forward=False,
                merged_sha=None,
                detail=(
                    f"merge of {branch!r} into {base_branch!r} did not start: "
                    f"{result.stderr or result.error}; retry next pass"
                ),
            )
        return LocalMergeOutcome(
            status="conflict",
            fast_forward=False,
            merged_sha=None,
            detail=(f"merge of {branch!r} into {base_branch!r} conflicted; aborted"),
            conflicted_paths=conflicted,
        )
    finally:
        if remove_after:
            remove_worktree(repo_root, merge_wt)


def local_pr_dict(local_entry: dict[str, Any]) -> dict[str, Any]:
    """Project a local-lane record into the ``pr`` dict shape shared helpers read.

    ``_write_rework_prompt``/``_route_to_rework``/``check_test_adequacy`` all
    consume the GitHub ``pr`` dict shape (``number``/``title``/``headRefName``/
    ``headRefOid``/``baseRefName``/``url``). There is no ``pr_view`` to call on
    a no-remote backend, so the lane's own state record is the source.
    """
    branch = str(local_entry.get("branch") or local_entry.get("headRefName") or "")
    return {
        "number": int(local_entry.get("number") or local_entry.get("issue_number") or 0),
        "title": local_entry.get("title") or "",
        "url": "",
        "state": "OPEN",
        "headRefName": branch,
        "headRefOid": local_entry.get("headRefOid"),
        "baseRefName": local_entry.get("baseRefName"),
        "isCrossRepository": False,
        "local": True,
    }


def synthesize_open_pr(local_entry: dict[str, Any]) -> dict[str, Any] | None:
    """Project a local-lane record into the open-PR dict shape reconcile consumes.

    ``reconcile.detect_drift`` derives "does this issue have a live PR" from
    the fetched PR list. A no-remote repo's lane record IS the live review
    unit, so the local lane injects these synthetic entries into that list:
    ``state_pr_missing_on_github`` stays quiet, ``open_prs_by_issue`` stays
    populated, and ``issue_active_label_no_open_pr`` never strips a local
    issue's ``reviewing``/``needs_rework`` labels. Only terminal records
    (merged/closed) produce no entry -- there is nothing live left to protect.

    Returns None for terminal/absent fields so the caller can skip cleanly.
    """
    if not is_local_pr_record(local_entry):
        return None
    if local_entry.get("status") in ("merged", "closed"):
        return None
    number = local_entry.get("number") or local_entry.get("issue_number")
    branch = local_entry.get("branch") or local_entry.get("headRefName")
    if number is None or not branch:
        return None
    return {
        "number": int(number),
        "state": "OPEN",
        "headRefName": branch,
        "headRefOid": local_entry.get("headRefOid"),
        "baseRefName": local_entry.get("baseRefName"),
        "isCrossRepository": False,
        "title": local_entry.get("title") or "",
        "body": "",
        "labels": [],
    }


def disabled_lane_switches(
    *, review_dispatch_enabled: bool, auto_merge_enabled: bool
) -> tuple[str, ...]:
    """The config keys of the local lane's kill switches currently turned off.

    On a ``local_issues`` repo an off value here is always an explicit
    operator choice: ``load_config`` re-defaults ``review_dispatch.enabled``
    on when the key is absent, and ``auto_merge.enabled`` defaults on -- so
    either reading ``False`` on such a repo is a kill switch in effect, not
    a missing default.
    """
    return tuple(
        key
        for key, enabled in (
            ("review_dispatch.enabled", review_dispatch_enabled),
            ("auto_merge.enabled", auto_merge_enabled),
        )
        if not enabled
    )


def _iso_dt(value: Any) -> datetime | None:
    """Parse a ``Z``/offset ISO-8601 string (or ``datetime``) to an aware value.

    Naive inputs are read as UTC -- the convention ``state.utc_now`` and the
    local issue-file scanner (file mtime stamped as ``...Z``) both write.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def stalled_review_ready_issues(
    parked: Sequence[Mapping[str, Any]],
    issues_state: Mapping[str, Any] | None,
    *,
    stall_hours: float,
    now: datetime | None = None,
) -> tuple[list[int], float]:
    """Issue numbers parked past ``stall_hours``, plus the oldest age in hours.

    ``parked`` is the backend's review-ready issue list (``gh.issue_list``
    dicts); ``issues_state`` is ``state["issues"]``. Age comes from the state
    entry's ``updated_at`` first -- it is the timestamp intake last observed
    for the issue -- falling back to the issue dict's ``updatedAt`` (the
    issue file's mtime on this backend, i.e. when the ``review_ready`` label
    write last touched the file). A parked issue with no usable timestamp is
    skipped rather than alarmed on: "age unknown" is a data gap, not
    evidence of a stall.
    """
    resolved_now = now if now is not None else datetime.now(UTC)
    stalled: list[int] = []
    oldest = 0.0
    for issue in parked:
        number = issue.get("number")
        if not isinstance(number, int):
            continue
        entry = (issues_state or {}).get(str(number))
        ts = _iso_dt(entry.get("updated_at")) if isinstance(entry, Mapping) else None
        if ts is None:
            ts = _iso_dt(issue.get("updatedAt"))
        if ts is None:
            continue
        age_hours = (resolved_now - ts).total_seconds() / 3600.0
        if age_hours > stall_hours:
            stalled.append(number)
            oldest = max(oldest, age_hours)
    return sorted(stalled), round(oldest, 1)


def kill_switch_stall_payloads(
    *,
    review_dispatch_enabled: bool,
    auto_merge_enabled: bool,
    parked: Sequence[Mapping[str, Any]],
    issues_state: Mapping[str, Any] | None,
    stall_hours: float,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """One ``local_lane_kill_switch_stalled`` payload per disabled lane switch.

    The single shared evaluation of the issue #1968 stall condition --
    ``_local_kill_switch_stall_alarm``'s emit site and ``charlie doctor``'s
    matching check both derive from this so they can never disagree about
    which switches count as off or which issues count as stalled. An empty
    list is healthy: no disabled switch, the alarm muted (``stall_hours``
    <= 0), or no review-ready issue parked past the threshold.
    """
    disabled = disabled_lane_switches(
        review_dispatch_enabled=review_dispatch_enabled,
        auto_merge_enabled=auto_merge_enabled,
    )
    if not disabled or stall_hours <= 0:
        return []
    stalled, oldest = stalled_review_ready_issues(
        parked, issues_state, stall_hours=stall_hours, now=now
    )
    if not stalled:
        return []
    return [
        {
            "switch": switch,
            "issue_numbers": stalled,
            "oldest_age_hours": oldest,
            "threshold_hours": stall_hours,
        }
        for switch in disabled
    ]
