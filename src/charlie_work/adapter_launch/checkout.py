"""Checkout launch phase shared by the adapter launch functions.

The phase creates either a worker worktree or a Review checkout, classifies a
checkout failure into the fields both Sidecar records already carry, and knows
which teardown rule applies to the checkout it created. It never emits an
Event, writes a Sidecar, starts a Terminal record, or touches a Writer marker:
those adapter-specific decisions stay in the launch functions.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from ..config import OrchestratorConfig
from ..post_mortem import merge_attempt_snapshot
from ..review_checkouts import review_checkout_kwargs
from ..worktree import (
    LiveWorkerRedispatchError,
    ReworkBranchConflictError,
    WorktreeForeignWriterError,
    WorktreeInfo,
    WorktreeProbeFailedError,
    WorktreeUnsafeError,
    create_review_checkout,
    create_worktree,
    remove_review_checkout,
    remove_worktree,
)


@dataclass(frozen=True)
class WorkerCheckout:
    branch: str
    worktrees_dir: Path | None = None
    venv_source: Path | None = None
    materialize_dirs: tuple[str, ...] = ()
    rework: bool = False
    recovery: Mapping[str, Any] | None = None
    base_ref: str = ""
    config: OrchestratorConfig | None = None
    prior_sidecar: Path | None = None


@dataclass(frozen=True)
class ReviewCheckout:
    head_sha: str
    review_checkouts: Path | None = None
    legacy_review_checkouts: Path | None = None


@dataclass(frozen=True)
class CheckoutPlan:
    repo_root: Path
    number: int  # issue number, or PR number for a Reviewer
    sessions_dir: Path  # the reviews dir for a Reviewer
    spec: WorkerCheckout | ReviewCheckout


class Teardown(StrEnum):
    REMOVE_REVIEW_CHECKOUT = "remove_review_checkout"
    LEAVE_FOREIGN = "leave_foreign"
    REMOVE_WORKTREE_AND_BRANCH = "remove_worktree_and_branch"
    REMOVE_WORKTREE_KEEP_BRANCH = "remove_worktree_keep_branch"


@dataclass(frozen=True)
class CheckoutReady:
    plan: CheckoutPlan
    worktree: WorktreeInfo
    teardown: Teardown


@dataclass(frozen=True)
class CheckoutFailed:
    error: str
    failure_kind: str | None = None
    worktree_path: str = ""
    pid: int | None = None
    process_start_time: float | None = None
    inconclusive_probe_deferred_count: int = 0


@dataclass(frozen=True)
class CheckoutOps:
    create_worktree: Callable[..., WorktreeInfo]
    create_review_checkout: Callable[..., WorktreeInfo]
    remove_worktree: Callable[..., Any]
    remove_review_checkout: Callable[..., Any]


def checkout_failure_from(exc: BaseException) -> CheckoutFailed:
    """Map one checkout exception to the Sidecar failure fields it carries."""
    if isinstance(exc, WorktreeProbeFailedError):
        # Transient probe contention (e.g. index lock), not a confirmed-dirty
        # worktree. Must stay off DETERMINISTIC_ESCALATION_FAILURE_KINDS so it
        # takes the ordinary redispatch-cap path (issue #288 follow-up, PR #314).
        failure_kind = "worktree_probe_failed"
    elif isinstance(exc, WorktreeUnsafeError):
        # Issue #807: the discriminator (shim dirt vs local commits) is
        # computed at detection time and carried on the exception, so the
        # launch shim emits a distinct failure_kind without classifying
        # after the fact.
        failure_kind = exc.kind
    elif isinstance(exc, ReworkBranchConflictError):
        failure_kind = "rework_branch_conflict"
    elif isinstance(exc, WorktreeForeignWriterError):
        failure_kind = "worktree_foreign_writer"
    elif isinstance(exc, LiveWorkerRedispatchError):
        failure_kind = "live_worker_redispatch_averted"
    else:
        failure_kind = None
    return CheckoutFailed(
        error=str(exc)
        if isinstance(exc, (LiveWorkerRedispatchError, WorktreeForeignWriterError))
        else f"worktree creation failed: {exc}",
        failure_kind=failure_kind,
        # str() is load-bearing: the exception stores a Path, and an
        # unserializable field here destroys this whole failure record
        # mid-json.dump, downgrading the diagnosis to a generic launch
        # failure that burns the rework cap (issue #1184).
        worktree_path=str(getattr(exc, "worktree_path", ""))
        if isinstance(exc, WorktreeForeignWriterError)
        else "",
        pid=exc.pid if isinstance(exc, LiveWorkerRedispatchError) else getattr(exc, "pid", None),
        process_start_time=exc.process_start_time
        if isinstance(exc, LiveWorkerRedispatchError)
        else None,
        inconclusive_probe_deferred_count=exc.inconclusive_probe_deferred_count
        if isinstance(exc, LiveWorkerRedispatchError)
        else 0,
    )


def decide_teardown(spec: WorkerCheckout | ReviewCheckout, *, foreign_adopted: bool) -> Teardown:
    """Choose the one teardown rule a successful checkout will need later."""
    if isinstance(spec, ReviewCheckout):
        return Teardown.REMOVE_REVIEW_CHECKOUT
    if foreign_adopted:
        # Issue #1476: the checkout belongs to whoever created it — a launch
        # failure must never delete a borrowed worktree.
        return Teardown.LEAVE_FOREIGN
    if spec.rework:
        return Teardown.REMOVE_WORKTREE_KEEP_BRANCH
    return Teardown.REMOVE_WORKTREE_AND_BRANCH


def _prior_inconclusive_count(path: Path) -> int:
    """Read a prior Sidecar's Signal-1 deferral counter, defaulting to zero."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return 0
    if not isinstance(payload, dict):
        return 0
    raw = payload.get("inconclusive_probe_deferred_count")
    if raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _module_ops() -> CheckoutOps:
    return CheckoutOps(
        create_worktree, create_review_checkout, remove_worktree, remove_review_checkout
    )


def prepare_checkout(
    plan: CheckoutPlan, ops: CheckoutOps | None = None
) -> CheckoutReady | CheckoutFailed:
    """Create the planned checkout, returning failure fields instead of raising."""
    if ops is None:
        ops = _module_ops()
    spec = plan.spec
    recovery = spec.recovery if isinstance(spec, WorkerCheckout) else None
    if (
        isinstance(spec, WorkerCheckout)
        and spec.recovery is not None
        and spec.prior_sidecar is not None
    ):
        recovery = dict(spec.recovery)
        recovery.setdefault(
            "inconclusive_probe_deferred_count",
            _prior_inconclusive_count(spec.prior_sidecar),
        )
    try:
        if isinstance(spec, ReviewCheckout):
            if not spec.head_sha:
                raise ValueError(f"review launch requires head_sha for PR #{plan.number}")
            worktree = ops.create_review_checkout(
                plan.repo_root,
                plan.number,
                spec.head_sha,
                reviews_dir=plan.sessions_dir,
                **review_checkout_kwargs(
                    plan.sessions_dir, spec.review_checkouts, spec.legacy_review_checkouts
                ),
            )
        else:
            worktree = ops.create_worktree(
                plan.repo_root,
                spec.branch,
                worktrees_dir=spec.worktrees_dir,
                venv_source=spec.venv_source,
                materialize_dirs=spec.materialize_dirs,
                rework=spec.rework,
                recovery=recovery,
                base_ref=spec.base_ref,
                issue_number=plan.number,
                config=spec.config,
                sessions_dir=plan.sessions_dir,
            )
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        return checkout_failure_from(exc)

    # A redispatch may have just preserved the prior attempt's branch tip
    # (issue #261) — fold that into whatever post-mortem sidecar already
    # exists for this issue so the ref is discoverable alongside the block
    # diagnosis it belongs to. Best-effort: never blocks or fails dispatch.
    if worktree.attempt_snapshot is not None and worktree.attempt_snapshot.ref_name is not None:
        merge_attempt_snapshot(plan.sessions_dir, plan.number, worktree.attempt_snapshot)

    return CheckoutReady(
        plan,
        worktree,
        decide_teardown(plan.spec, foreign_adopted=worktree.foreign_adopted),
    )


def teardown_checkout(ready: CheckoutReady, ops: CheckoutOps | None = None) -> None:
    """Run the one removal action decided when the checkout was prepared."""
    if ops is None:
        ops = _module_ops()
    plan = ready.plan
    spec = plan.spec
    if ready.teardown is Teardown.REMOVE_REVIEW_CHECKOUT:
        ops.remove_review_checkout(
            plan.repo_root,
            plan.number,
            reviews_dir=plan.sessions_dir,
            **review_checkout_kwargs(
                plan.sessions_dir, spec.review_checkouts, spec.legacy_review_checkouts
            ),
        )
    elif ready.teardown is Teardown.LEAVE_FOREIGN:
        return
    elif ready.teardown in {
        Teardown.REMOVE_WORKTREE_AND_BRANCH,
        Teardown.REMOVE_WORKTREE_KEEP_BRANCH,
    }:
        ops.remove_worktree(
            plan.repo_root,
            ready.worktree.path,
            force=True,
            branch=spec.branch if ready.teardown is Teardown.REMOVE_WORKTREE_AND_BRANCH else None,
        )
