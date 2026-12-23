from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .safe_ref import require_valid_ref_name
from .subprocess_runner import RunResult, command_failure_message, run_captured

_DEFAULT_TIMEOUT_SECONDS = 60

SALVAGE_REF_PREFIX = "refs/heads/salvage"

_REMOTE_REF_PATTERNS = ("refs/heads/*", "refs/pull/*/head")

_TRACKING_PREFIX = "refs/remotes/origin/"

RunRemote = Callable[[list[str], Path], RunResult]


def salvage_ref_for_branch(branch: str) -> str:
    return f"{SALVAGE_REF_PREFIX}/{branch}"


@dataclass(frozen=True)
class StrandedTipOutcome:
    ref_name: str | None
    commit_sha: str | None
    pushed: bool = False
    error: str | None = None


def preserve_stranded_branch_tip(
    repo_root: Path, branch: str, run_remote: RunRemote
) -> StrandedTipOutcome:
    try:
        branch = require_valid_ref_name(branch, context="stranded-tip branch")
    except ValueError as exc:
        return StrandedTipOutcome(ref_name=None, commit_sha=None, error=str(exc))

    local_ref = f"refs/heads/{branch}"
    tip_result = run_captured(
        ["git", "rev-parse", "--verify", "-q", local_ref],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    tip = tip_result.stdout.strip()
    if not tip_result.ok or not tip:
        return StrandedTipOutcome(
            ref_name=None,
            commit_sha=None,
            error=f"cannot resolve {local_ref} to a commit to preserve",
        )

    advertised = _advertised_remote_refs(repo_root, run_remote)
    if advertised is not None:
        holder = _remote_ref_holding_tip(repo_root, tip, advertised)
        if holder is not None:
            return StrandedTipOutcome(ref_name=holder, commit_sha=tip)

    salvage_ref = salvage_ref_for_branch(branch)
    push_command = ["git", "push", "origin", f"{tip}:{salvage_ref}"]
    push_result = run_captured(
        push_command, cwd=repo_root, timeout_seconds=_DEFAULT_TIMEOUT_SECONDS
    )
    if not push_result.ok:
        detail = command_failure_message(push_command, push_result, "git push failed")
        return StrandedTipOutcome(
            ref_name=None, commit_sha=tip, error=f"push to {salvage_ref} failed: {detail}"
        )

    readback = run_remote(["git", "ls-remote", "origin", salvage_ref], repo_root)
    remote_sha = readback.stdout.split()[0] if readback.ok and readback.stdout.strip() else None
    if remote_sha != tip:
        return StrandedTipOutcome(
            ref_name=None,
            commit_sha=tip,
            error=(
                f"push to {salvage_ref} reported success but the remote does not "
                f"advertise {tip[:12]} there (saw {remote_sha or 'nothing'})"
            ),
        )
    return StrandedTipOutcome(ref_name=salvage_ref, commit_sha=tip, pushed=True)


def _advertised_remote_refs(repo_root: Path, run_remote: RunRemote) -> dict[str, str] | None:
    result = run_remote(["git", "ls-remote", "origin", *_REMOTE_REF_PATTERNS], repo_root)
    if not result.ok:
        return None
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if sha.strip() and ref.strip():
            refs[ref.strip()] = sha.strip()
    return refs


def _remote_ref_holding_tip(repo_root: Path, tip: str, advertised: dict[str, str]) -> str | None:
    exact = sorted(
        (ref for ref, sha in advertised.items() if sha == tip),
        key=lambda ref: (not ref.startswith("refs/heads/"), ref),
    )
    if exact:
        return exact[0]

    contains = run_captured(
        [
            "git",
            "for-each-ref",
            "--contains",
            tip,
            "--format=%(objectname) %(refname)",
            _TRACKING_PREFIX.rstrip("/"),
        ],
        cwd=repo_root,
        timeout_seconds=_DEFAULT_TIMEOUT_SECONDS,
    )
    if not contains.ok:
        return None
    for line in sorted(contains.stdout.splitlines()):
        sha, _, tracking = line.partition(" ")
        if not tracking.startswith(_TRACKING_PREFIX):
            continue
        name = tracking[len(_TRACKING_PREFIX) :]
        remote_ref = f"refs/heads/{name}"
        if name and name != "HEAD" and advertised.get(remote_ref) == sha:
            return remote_ref
    return None
