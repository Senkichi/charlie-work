from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import git_probes, git_retry, subprocess_runner
from .git_probes import GitExec
from .safe_ref import require_valid_ref_name
from .subprocess_runner import RunResult

SALVAGE_REF_PREFIX = "refs/heads/salvage"

_REMOTE_REF_PATTERNS = ("refs/heads/*", "refs/pull/*/head")

_TRACKING_PREFIX = "refs/remotes/origin/"


def salvage_ref_for_branch(branch: str) -> str:
    return f"{SALVAGE_REF_PREFIX}/{branch}"


@dataclass(frozen=True)
class StrandedTipOutcome:
    ref_name: str | None
    commit_sha: str | None
    pushed: bool = False
    error: str | None = None


def preserve_stranded_branch_tip(repo_root: Path, branch: str, git: GitExec) -> StrandedTipOutcome:
    try:
        branch = require_valid_ref_name(branch, context="stranded-tip branch")
    except ValueError as exc:
        return StrandedTipOutcome(ref_name=None, commit_sha=None, error=str(exc))

    local_ref = f"refs/heads/{branch}"
    tip_answer = git_probes.ref_tip(repo_root, local_ref, via=git)
    tip = tip_answer.sha
    if not tip_answer.present or tip is None:
        return StrandedTipOutcome(
            ref_name=None,
            commit_sha=None,
            error=f"cannot resolve {local_ref} to a commit to preserve",
        )

    advertised = _advertised_remote_refs(repo_root, git)
    if advertised is not None:
        holder = _remote_ref_holding_tip(repo_root, tip, advertised, git)
        if holder is not None:
            return StrandedTipOutcome(ref_name=holder, commit_sha=tip)

    salvage_ref = salvage_ref_for_branch(branch)
    outcome = git_probes.push_to_origin(repo_root, f"{tip}:{salvage_ref}", salvage_ref, via=git)
    if outcome.status in {git_probes.PushStatus.REJECTED, git_probes.PushStatus.PUSH_TIMED_OUT}:
        return StrandedTipOutcome(
            ref_name=None,
            commit_sha=tip,
            error=f"push to {salvage_ref} failed: {outcome.failure.message}",
        )
    if not outcome.landed(tip):
        return StrandedTipOutcome(
            ref_name=None,
            commit_sha=tip,
            error=(
                f"push to {salvage_ref} reported success but the remote does not "
                f"advertise {tip[:12]} there (saw {outcome.remote_sha or 'nothing'})"
            ),
        )
    return StrandedTipOutcome(ref_name=salvage_ref, commit_sha=tip, pushed=True)


def _run_local(argv: list[str], cwd: Path, git: GitExec) -> RunResult:
    run = git.run if git.run is not None else subprocess_runner.run_captured
    return run(argv, cwd=cwd, timeout_seconds=git.local_seconds)


def _advertised_remote_refs(repo_root: Path, git: GitExec) -> dict[str, str] | None:
    result = git_retry.run_remote_read(
        ["git", "ls-remote", "origin", *_REMOTE_REF_PATTERNS],
        cwd=repo_root,
        timeout_seconds=git.remote_read_seconds,
        run_command=git.run,
    )
    if not result.ok:
        return None
    refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if sha.strip() and ref.strip():
            refs[ref.strip()] = sha.strip()
    return refs


def _remote_ref_holding_tip(
    repo_root: Path, tip: str, advertised: dict[str, str], git: GitExec
) -> str | None:
    exact = sorted(
        (ref for ref, sha in advertised.items() if sha == tip),
        key=lambda ref: (not ref.startswith("refs/heads/"), ref),
    )
    if exact:
        return exact[0]

    contains = _run_local(
        [
            "git",
            "for-each-ref",
            "--contains",
            tip,
            "--format=%(objectname) %(refname)",
            _TRACKING_PREFIX.rstrip("/"),
        ],
        repo_root,
        git,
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
