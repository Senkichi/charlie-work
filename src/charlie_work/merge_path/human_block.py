from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .model import FactNotGathered, Hold, HoldFacts

CHANGES_REQUESTED = "CHANGES_REQUESTED"

HUMAN_BLOCK_SOURCE_REVIEW_DECISION = "review_decision"
HUMAN_BLOCK_SOURCE_COMMENT = "comment"


@dataclass(frozen=True)
class HumanBlockRead:
    blocked: bool
    unavailable: bool = False
    source: str | None = None


def compile_verdict_pattern(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def classify_human_block(
    review_decision: str | None,
    comments: Sequence[Mapping[str, Any]],
    *,
    request_changes: re.Pattern[str],
    approved: re.Pattern[str],
    is_orchestrator_comment: Callable[[Mapping[str, Any]], bool],
    is_bot_comment: Callable[[Mapping[str, Any]], bool],
) -> HumanBlockRead:
    if review_decision == CHANGES_REQUESTED:
        return HumanBlockRead(True, source=HUMAN_BLOCK_SOURCE_REVIEW_DECISION)
    for comment in reversed(comments):
        if (
            not isinstance(comment, Mapping)
            or is_bot_comment(comment)
            or is_orchestrator_comment(comment)
        ):
            continue
        body = comment.get("body")
        if not isinstance(body, str):
            continue
        if request_changes.search(body):
            return HumanBlockRead(True, source=HUMAN_BLOCK_SOURCE_COMMENT)
        if approved.search(body):
            return HumanBlockRead(False)
    return HumanBlockRead(False)


@dataclass(frozen=True)
class HumanBlockGate:
    read_needed: bool
    blocked: bool = False
    unavailable: bool = False
    source: str | None = None

    @property
    def held(self) -> bool:
        return self.blocked or self.unavailable

    @property
    def holds(self) -> frozenset[Hold]:
        found: set[Hold] = set()
        if self.blocked:
            found.add(Hold.HUMAN_BLOCK)
        if self.unavailable:
            found.add(Hold.HUMAN_BLOCK_UNAVAILABLE)
        return frozenset(found)


def human_block_read_needed(enter: bool, holds: HoldFacts) -> bool:
    return bool(enter and holds.config.honor_human_block)


def human_block_gate(enter: bool, holds: HoldFacts) -> HumanBlockGate:
    if not human_block_read_needed(enter, holds):
        return HumanBlockGate(read_needed=False)
    if holds.human_block is None and not holds.human_block_unavailable:
        raise FactNotGathered("human_block is needed: a merge or hand-off is possible")
    return HumanBlockGate(
        read_needed=True,
        blocked=holds.human_block is True,
        unavailable=holds.human_block_unavailable,
        source=holds.human_block_source if holds.human_block is True else None,
    )
