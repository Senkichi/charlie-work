from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterable

from .config import LabelConfig
from .github import GitHubLike
from .instrumentation import log_event, query_events

logger = logging.getLogger(__name__)


class TransitionOutcome(Enum):
    APPLIED = "applied"
    PARTIAL_FAILURE = "partial_failure"
    NOTHING_CHANGED = "nothing_changed"


@dataclass(frozen=True)
class TransitionResult:
    outcome: TransitionOutcome
    add_failures: list[tuple[int, str]]
    remove_failures: list[tuple[int, str]]

    @property
    def ok(self) -> bool:
        return self.outcome is not TransitionOutcome.PARTIAL_FAILURE


def _edges(labels: LabelConfig) -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    def _compute_remove(
        add_labels: tuple[str, ...], extra_remove: tuple[str, ...] = ()
    ) -> tuple[str, ...]:
        if not add_labels:
            return ()
        to_remove = (labels.workflow_labels - set(add_labels)) | set(extra_remove)
        return tuple(sorted(to_remove))

    return {
        "queued": ((labels.queued,), _compute_remove((labels.queued,))),
        "dispatched": ((labels.in_progress,), _compute_remove((labels.in_progress,))),
        "review_started": (
            (labels.pr_open, labels.reviewing),
            _compute_remove((labels.pr_open, labels.reviewing)),
        ),
        "rework_requested": ((labels.needs_rework,), _compute_remove((labels.needs_rework,))),
        "rework_dispatched": ((labels.in_progress,), _compute_remove((labels.in_progress,))),
        "review_approved": ((labels.pr_open,), _compute_remove((labels.pr_open,))),
        "escalated": ((labels.human_needed,), _compute_remove((labels.human_needed,))),
        "blocked": ((labels.human_needed,), _compute_remove((labels.human_needed,))),
        "operator_queued": (
            (labels.operator_queue,),
            _compute_remove((labels.operator_queue,)),
        ),
        "merged": (
            (labels.done,),
            _compute_remove((labels.done,), extra_remove=(labels.ready, labels.merge_hold)),
        ),
        "closed_unmerged": (
            (),
            tuple(sorted(labels.active | {labels.ready, labels.merge_hold})),
        ),
        "redispatch_escalated": ((labels.human_needed,), _compute_remove((labels.human_needed,))),
        "redispatch_operator_queued": (
            (labels.operator_queue,),
            _compute_remove((labels.operator_queue,)),
        ),
        "human_merge_required": (
            (labels.operator_queue,),
            _compute_remove((labels.operator_queue,)),
        ),
        "local_work_ready": (
            (labels.review_ready,),
            _compute_remove((labels.review_ready,)),
        ),
        "unescalated_pr_open": ((labels.pr_open,), _compute_remove((labels.pr_open,))),
        "unescalated_requeued": ((), tuple(sorted(labels.workflow_labels))),
        "config_retirement_ready": (
            (labels.ready,),
            _compute_remove((labels.ready,)),
        ),
        "merged_pr_mention_flagged": (
            (labels.human_needed,),
            _compute_remove((labels.human_needed,)),
        ),
    }


def _label_state_map(labels: LabelConfig) -> dict[str, str]:
    return {
        labels.ready: "ready",
        labels.queued: "queued",
        labels.in_progress: "in_progress",
        labels.pr_open: "pr_open",
        labels.reviewing: "reviewing",
        labels.needs_rework: "needs_rework",
        labels.done: "done",
        labels.review_ready: "review_ready",
        labels.operator_queue: "operator_queue",
        labels.human_needed: "human_needed",
    }


_STATE_PRECEDENCE = (
    "ready",
    "queued",
    "in_progress",
    "pr_open",
    "reviewing",
    "needs_rework",
    "done",
    "review_ready",
    "operator_queue",
    "human_needed",
)

_EDGE_STATE_OVERRIDES = {
    "closed_unmerged": "closed",
    "unescalated_requeued": "ready",
}


def _state_for_labels(labels: LabelConfig, add: Iterable[str]) -> str | None:
    state_by_label = _label_state_map(labels)
    states = [state_by_label[label] for label in add if label in state_by_label]
    if not states:
        return None
    return max(states, key=_STATE_PRECEDENCE.index)


def _current_lifecycle_state(state_path: Path, issue_number: int) -> str | None:
    state: str | None = None
    for event in query_events(state_path, issue_number=issue_number):
        if event["kind"] == "lifecycle_transition":
            to_state = event["payload"].get("to_state")
            if isinstance(to_state, str):
                state = to_state
        elif event["kind"] == "ready_observed":
            state = "ready"
    return state


_READY_ABSENT_STATES = frozenset({"done", "closed"})


def ready_episode_open(state_path: Path, issue_number: int) -> bool:
    return _current_lifecycle_state(state_path, issue_number) not in (
        None,
        *_READY_ABSENT_STATES,
    )


def ready_observed_due(
    state_path: Path,
    labels: LabelConfig,
    issue_number: int,
    issue_labels: Iterable[str],
) -> bool:
    return labels.ready in issue_labels and not ready_episode_open(state_path, issue_number)


def _emit_lifecycle_transition(
    state_path: Path,
    *,
    repo: str | None,
    issue_number: int,
    pr_number: int | None,
    to_state: str,
    cause: str | None,
) -> None:
    from_state = _current_lifecycle_state(state_path, issue_number)
    if from_state == to_state:
        return
    log_event(
        state_path,
        "lifecycle_transition",
        {
            "issue_number": issue_number,
            "pr_number": pr_number,
            "from_state": from_state,
            "to_state": to_state,
            "cause": cause,
        },
        repo=repo,
    )


def apply_issue_labels(
    gh: GitHubLike,
    labels: LabelConfig,
    issue_number: int,
    *,
    add: Iterable[str] = (),
    remove: Iterable[str] = (),
    to_state: str | None = None,
    state_path: Path | None,
    repo: str | None = None,
    pr_number: int | None = None,
    cause: str | None = None,
) -> TransitionResult:
    add = tuple(add)
    remove = tuple(remove)
    add_failures: list[tuple[int, str]] = []
    remove_failures: list[tuple[int, str]] = []

    for label in add:
        if not gh.add_issue_label(issue_number, label):
            add_failures.append((issue_number, label))

    for label in remove:
        if not gh.remove_issue_label(issue_number, label):
            remove_failures.append((issue_number, label))

    if add_failures or remove_failures:
        logger.warning(
            "label_transition issue=%d cause=%s outcome=partial_failure "
            "add_failures=%s remove_failures=%s",
            issue_number,
            cause,
            add_failures,
            remove_failures,
        )
        return TransitionResult(TransitionOutcome.PARTIAL_FAILURE, add_failures, remove_failures)

    resolved_state = to_state or _state_for_labels(labels, add)
    if resolved_state is not None and state_path is not None and not getattr(gh, "dry_run", False):
        _emit_lifecycle_transition(
            state_path,
            repo=repo,
            issue_number=issue_number,
            pr_number=pr_number,
            to_state=resolved_state,
            cause=cause,
        )
    if not add and not remove:
        logger.info(
            "label_transition issue=%d cause=%s outcome=nothing_changed",
            issue_number,
            cause,
        )
        return TransitionResult(TransitionOutcome.NOTHING_CHANGED, [], [])
    logger.info(
        "label_transition issue=%d cause=%s outcome=applied add=%s remove=%s",
        issue_number,
        cause,
        add,
        remove,
    )
    return TransitionResult(TransitionOutcome.APPLIED, [], [])


def transition(
    gh: GitHubLike,
    labels: LabelConfig,
    issue_number: int,
    event: str,
    *,
    state_path: Path | None,
    repo: str | None = None,
    pr_number: int | None = None,
    cause: str | None = None,
) -> TransitionResult:
    add, remove = _edges(labels)[event]
    return apply_issue_labels(
        gh,
        labels,
        issue_number,
        add=add,
        remove=remove,
        to_state=_EDGE_STATE_OVERRIDES.get(event),
        state_path=state_path,
        repo=repo,
        pr_number=pr_number,
        cause=cause or event,
    )
