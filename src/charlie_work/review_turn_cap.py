"""Reviewer turn-cap helpers.

These helpers were moved verbatim from ``workflow.py``; ``workflow.py``
re-exports them so existing callers and tests keep their import paths.
"""

from __future__ import annotations

from pathlib import Path

from .attachment_budget_prompt import _diff_file_summary
from .config import ReviewDispatchConfig


def _max_touched_file_line_count(diff: str, repo_root: Path) -> int:
    """Return the largest line count among files touched by ``diff`` (issue #1439).

    The review turn cap scales with the size of the files a diff touches, not
    the diff itself: a PR threading a 25k-line monolith costs the reviewer far
    more grep -> Read-window navigation than the diff's line count suggests.
    File sizes are read from ``repo_root`` (the orchestrator's checkout). For
    files not present there (e.g. newly added in the PR), the per-file added
    line count from the diff is used as the size -- a new file's size IS its
    added lines. Returns 0 for an empty diff.
    """
    _total, files = _diff_file_summary(diff)
    max_lines = 0
    for name, added, _deleted in files:
        if not name:
            continue
        candidate = name
        # Unified diff ``+++`` paths are prefixed with ``b/``; strip it so the
        # path resolves under ``repo_root``. A literal ``b/...`` file would be
        # vanishingly rare and only makes the lookup miss (falling back to the
        # added-line count), never reads the wrong file.
        if candidate.startswith("b/"):
            candidate = candidate[2:]
        path = repo_root / candidate
        line_count = 0
        if path.exists() and path.is_file():
            try:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    line_count = sum(1 for _ in handle)
            except OSError:
                line_count = 0
        else:
            # New file (not present at repo_root): its size is the added lines.
            line_count = added
        if line_count > max_lines:
            max_lines = line_count
    return max_lines


def structure_turn_cap_multiplier(
    max_touched_file_lines: int, config: ReviewDispatchConfig
) -> int:
    """Structure-aware multiplier for the review turn cap (issue #1439).

    Returns ``turn_cap_large_file_multiplier`` (clamped to
    ``turn_cap_max_multiplier``) when ``max_touched_file_lines`` exceeds
    ``turn_cap_large_file_threshold``, else 1. A threshold of 0 disables the
    structure bonus (every diff uses the base cap).
    """
    threshold = config.turn_cap_large_file_threshold
    if threshold <= 0:
        return 1
    if max_touched_file_lines > threshold:
        return min(config.turn_cap_large_file_multiplier, config.turn_cap_max_multiplier)
    return 1


def resolve_review_turn_cap(
    base_max_turns: int,
    structure_multiplier: int,
    miss_streak: int,
    config: ReviewDispatchConfig,
) -> int:
    """Final reviewer turn cap after structure + miss-escalation (issue #1439).

    ``effective_multiplier = min(structure_multiplier + miss_streak,
    turn_cap_max_multiplier)``, clamped to a floor of 1.
    ``final_cap = base_max_turns * effective_multiplier``. A ``base_max_turns``
    of 0 (unlimited) stays 0.
    """
    if base_max_turns <= 0:
        return 0
    effective = min(
        max(structure_multiplier + miss_streak, 1),
        config.turn_cap_max_multiplier,
    )
    return base_max_turns * effective
