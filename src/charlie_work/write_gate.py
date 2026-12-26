from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from .config import LabelConfig
from .github import GitHubLike
from .instrumentation import log_event
from .labels import (
    TransitionOutcome,
    TransitionResult,
    apply_issue_labels,
    transition,
)
from .process_utils import kill_orphan_pid, kill_process_tree
from .state import append_event, save_state


@dataclass(frozen=True)
class WriteGate:
    dry_run: bool
    state_path: Path
    repo: str

    def save_state(self, data: dict[str, Any]) -> dict[str, Any]:
        if self.dry_run:
            return data
        return save_state(self.state_path, data)

    def append_event(
        self,
        data: dict[str, Any],
        kind: str,
        payload: dict[str, Any],
        max_size: int | None = None,
        *,
        level: str | None = None,
    ) -> dict[str, Any]:
        if self.dry_run:
            return data
        return append_event(
            data,
            kind,
            payload,
            max_size,
            state_path=self.state_path,
            repo=self.repo,
            level=level,
        )

    def record_event(
        self,
        state: dict[str, Any],
        kind: str,
        payload: dict[str, Any],
        *,
        level: str | None = None,
    ) -> dict[str, Any]:
        if self.dry_run:
            return state
        return append_event(
            state,
            kind,
            payload,
            state_path=self.state_path,
            repo=self.repo,
            level=level,
        )

    def log_event(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        correlation_id: str | None = None,
        level: str | None = None,
    ) -> None:
        if self.dry_run:
            return None
        return log_event(
            self.state_path,
            kind,
            payload,
            repo=self.repo,
            correlation_id=correlation_id,
            level=level,
        )

    def transition(
        self,
        gh: GitHubLike,
        labels: LabelConfig,
        issue_number: int,
        event: str,
        *,
        pr_number: int | None = None,
        cause: str | None = None,
    ) -> TransitionResult:
        if self.dry_run:
            return TransitionResult(TransitionOutcome.NOTHING_CHANGED, [], [])
        return transition(
            gh,
            labels,
            issue_number,
            event,
            state_path=self.state_path,
            repo=self.repo,
            pr_number=pr_number,
            cause=cause,
        )

    def apply_issue_labels(
        self,
        gh: GitHubLike,
        labels: LabelConfig,
        issue_number: int,
        *,
        add: Iterable[str] = (),
        remove: Iterable[str] = (),
        to_state: str | None = None,
        pr_number: int | None = None,
        cause: str | None = None,
    ) -> TransitionResult:
        if self.dry_run:
            return TransitionResult(TransitionOutcome.NOTHING_CHANGED, [], [])
        return apply_issue_labels(
            gh,
            labels,
            issue_number,
            add=add,
            remove=remove,
            to_state=to_state,
            state_path=self.state_path,
            repo=self.repo,
            pr_number=pr_number,
            cause=cause,
        )

    def kill_process(self, pid: int) -> None:
        if self.dry_run:
            return None
        return kill_orphan_pid(pid)

    def kill_process_tree(self, pid: int, expected_start_time: float | None = None) -> list[int]:
        if self.dry_run:
            return []
        return kill_process_tree(pid, expected_start_time)


def require_write_gate(write_gate: object) -> "WriteGate":
    if not isinstance(write_gate, WriteGate):
        raise TypeError(
            f"write_gate is required and must be a WriteGate instance; "
            f"got {write_gate!r}. A missing gate must never be treated as "
            f"an implicit write-allowed default."
        )
    return write_gate
