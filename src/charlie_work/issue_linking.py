from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from charlie_work.config import OrchestratorConfig

_CLOSING_KEYWORDS_ALT = r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)"
_CLOSING_KEYWORD_REF = re.compile(_CLOSING_KEYWORDS_ALT + r"\s+#(\d+)", flags=re.IGNORECASE)

_BRANCH_ISSUE_REF = re.compile(r"issue[-_/](\d+)", flags=re.IGNORECASE)

_NEGATION_WHOLE_WORDS = ("not", "never", "without", "cannot")
_NEGATION_CONTRACTION_SUFFIX = "n't"
_NEGATION_RE = re.compile(
    r"\b(?:" + "|".join(_NEGATION_WHOLE_WORDS) + r")\b|" + re.escape(_NEGATION_CONTRACTION_SUFFIX),
    flags=re.IGNORECASE,
)
_NEGATION_LOOKBEHIND_CHARS = 32


def _has_preceding_negation(text: str, match_start: int) -> bool:
    window_start = max(0, match_start - _NEGATION_LOOKBEHIND_CHARS)
    return bool(_NEGATION_RE.search(text, window_start, match_start))


def iter_unnegated_closing_keyword_matches(text: str) -> Iterator[re.Match[str]]:
    for match in _CLOSING_KEYWORD_REF.finditer(text):
        if not _has_preceding_negation(text, match.start()):
            yield match


def _first_unnegated_closing_keyword_match(text: str) -> re.Match[str] | None:
    return next(iter_unnegated_closing_keyword_matches(text), None)


def linked_issue_number(
    pr: dict[str, Any],
    *,
    is_cross_repository: bool | None,
    branch_prefix: str,
    branch_issue_validator: Callable[[int], bool] | None = None,
) -> int | None:
    if is_cross_repository is True or is_cross_repository is None:
        return None

    head = str(pr.get("headRefName") or "")
    match = _BRANCH_ISSUE_REF.search(head)
    if match:
        has_correct_prefix = head.startswith(branch_prefix)
        if has_correct_prefix:
            candidate = int(match.group(1))
            if branch_issue_validator is None or branch_issue_validator(candidate):
                return candidate
    for text in (str(pr.get("title") or ""), str(pr.get("body") or "")):
        match = _first_unnegated_closing_keyword_match(text)
        if match:
            return int(match.group(1))
    return None


_DISPATCH_PROVENANCE_KEYS = ("dispatched_at", "branch_name")


def fleet_owns_pr(
    pr: Mapping[str, Any],
    issue_labels: Iterable[str],
    issue_state_entry: Mapping[str, Any] | None,
    config: OrchestratorConfig,
) -> bool:
    if not config.review.require_fleet_ownership:
        return True
    if pr.get("isCrossRepository") is not False:
        return False
    if str(pr.get("headRefName") or "").startswith(config.dispatch.branch_prefix):
        return True
    if config.labels.ready in set(issue_labels):
        return True
    return bool(issue_state_entry) and any(
        issue_state_entry.get(key) for key in _DISPATCH_PROVENANCE_KEYS
    )
