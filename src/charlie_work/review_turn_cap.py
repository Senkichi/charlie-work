from __future__ import annotations

from pathlib import Path

from .attachment_budget_prompt import _diff_file_summary
from .config import ReviewDispatchConfig


def _max_touched_file_line_count(diff: str, repo_root: Path) -> int:
    _total, files = _diff_file_summary(diff)
    max_lines = 0
    for name, added, _deleted in files:
        if not name:
            continue
        candidate = name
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
            line_count = added
        if line_count > max_lines:
            max_lines = line_count
    return max_lines


def structure_turn_cap_multiplier(
    max_touched_file_lines: int, config: ReviewDispatchConfig
) -> int:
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
    if base_max_turns <= 0:
        return 0
    effective = min(
        max(structure_multiplier + miss_streak, 1),
        config.turn_cap_max_multiplier,
    )
    return base_max_turns * effective
