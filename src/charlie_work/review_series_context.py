"""Series-context derivation for review prompts (issue #3825)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping


@dataclass(frozen=True)
class SeriesUnit:
    number: int
    title: str
    ordinal: int | None


@dataclass(frozen=True)
class SeriesContext:
    series_name: str | None
    ordinal: int | None
    later_units: tuple[SeriesUnit, ...]


@dataclass(frozen=True)
class _SeriesIdentity:
    series_key: str | None
    series_name: str | None
    ordinal: int | None
    listed_later_numbers: tuple[int, ...]


_SERIES_TITLE_RE = re.compile(r"^(.+?)\s+(\d{1,3})\s*:\s*\S", re.IGNORECASE)
_SERIES_BODY_RE = re.compile(
    r"^(?:[-*+]\s+)?unit\s+(\d{1,3})\s+of\s+the\s+"
    r"([a-z0-9][a-z0-9 -]{0,100}?)\s+series(?:\s*[;.]\s*|\s*$)",
    re.IGNORECASE,
)
_LATER_UNITS_RE = re.compile(r"\blater\s+units?\b", re.IGNORECASE)
_ISSUE_REF_RE = re.compile(r"(?:#|/issues/)(\d+)\b")
_MARKDOWN_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_MARKDOWN_HEADING_RE = re.compile(r"^#{1,6}\s")


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _series_key(name: str) -> str:
    return re.sub(r"[-\s]+", "-", name.strip().casefold()).strip("-")


def _title_identity(title: str) -> tuple[str, str, int] | None:
    match = _SERIES_TITLE_RE.match(title.strip())
    if match is None:
        return None
    name = _series_key(match.group(1))
    return (name, name, int(match.group(2)))


def _body_identity(body: str) -> tuple[str, str, int] | None:
    for line in body.splitlines():
        match = _SERIES_BODY_RE.match(line.strip())
        if match is not None:
            name = _series_key(match.group(2))
            return (name, name, int(match.group(1)))
    return None


def _dedupe(numbers: Iterable[int]) -> tuple[int, ...]:
    seen: set[int] = set()
    result: list[int] = []
    for number in numbers:
        if number not in seen:
            seen.add(number)
            result.append(number)
    return tuple(result)


def _listed_later_unit_numbers(body: str) -> tuple[int, ...]:
    numbers: list[int] = []
    capturing = False
    captured_in_block = False
    for line in body.splitlines():
        refs = [int(match.group(1)) for match in _ISSUE_REF_RE.finditer(line)]
        if _LATER_UNITS_RE.search(line):
            numbers.extend(refs)
            capturing = True
            captured_in_block = bool(refs)
            continue
        if not capturing:
            continue
        stripped = line.strip()
        if _MARKDOWN_HEADING_RE.match(stripped):
            capturing = False
            continue
        if not stripped:
            if captured_in_block:
                capturing = False
            continue
        if _MARKDOWN_LIST_ITEM_RE.match(line) or stripped.startswith("|"):
            numbers.extend(refs)
            captured_in_block = captured_in_block or bool(refs)
            continue
        capturing = False
    return _dedupe(numbers)


def _series_identity(issue: Mapping[str, Any]) -> _SeriesIdentity | None:
    title_identity = _title_identity(_text(issue.get("title")))
    body = _text(issue.get("body"))
    body_identity = _body_identity(body)
    listed_later_numbers = _listed_later_unit_numbers(body)

    if title_identity is not None and body_identity is not None:
        if title_identity[:2] != body_identity[:2] or title_identity[2] != body_identity[2]:
            return None

    identity = title_identity or body_identity
    if identity is None:
        if not listed_later_numbers:
            return None
        return _SeriesIdentity(None, None, None, listed_later_numbers)
    return _SeriesIdentity(identity[0], identity[1], identity[2], listed_later_numbers)


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_open(issue: Mapping[str, Any]) -> bool:
    state = issue.get("state")
    return state is None or str(state).upper() == "OPEN"


def issue_may_be_series(issue: Mapping[str, Any]) -> bool:
    """Whether an issue carries enough series shape to justify an open-issue scan."""
    return _series_identity(issue) is not None


def build_series_context(
    issue: Mapping[str, Any],
    open_issues: Iterable[Mapping[str, Any]],
) -> SeriesContext | None:
    """Build the review-time series context from the already-open issue list.

    Ordering and same-series membership come from the units' own ordinal
    declarations. A body-listed unit is never enough to override those
    declarations; when both ordinals are known, a non-later unit is excluded.
    """
    identity = _series_identity(issue)
    current_number = _int_or_none(issue.get("number"))
    if identity is None or current_number is None:
        return None

    direct_units: dict[int, SeriesUnit] = {}
    explicit_candidates: dict[int, tuple[SeriesUnit, str | None]] = {}
    for candidate in open_issues:
        if not _is_open(candidate):
            continue
        number = _int_or_none(candidate.get("number"))
        if number is None or number == current_number:
            continue
        candidate_identity = _series_identity(candidate)
        if candidate_identity is None and number not in identity.listed_later_numbers:
            continue
        candidate_ordinal = candidate_identity.ordinal if candidate_identity is not None else None
        candidate_series_key = (
            candidate_identity.series_key if candidate_identity is not None else None
        )
        unit = SeriesUnit(
            number=number,
            title=_text(candidate.get("title")),
            ordinal=candidate_ordinal,
        )
        same_series = (
            identity.series_key is not None and candidate_series_key == identity.series_key
        )
        is_later = (
            identity.ordinal is not None
            and candidate_ordinal is not None
            and candidate_ordinal > identity.ordinal
        )
        if same_series and is_later:
            direct_units[number] = unit
            continue
        if number not in identity.listed_later_numbers:
            continue
        conflicts_with_current_series = (
            identity.series_key is not None
            and candidate_series_key is not None
            and candidate_series_key != identity.series_key
        )
        contradicted_later_order = (
            identity.ordinal is not None and candidate_ordinal is not None and not is_later
        )
        if conflicts_with_current_series or contradicted_later_order:
            continue
        explicit_candidates[number] = (unit, candidate_series_key)

    explicit_keys = {
        series_key for _unit, series_key in explicit_candidates.values() if series_key is not None
    }
    explicit_units: dict[int, SeriesUnit] = {}
    inferred_key: str | None = None
    if len(explicit_keys) <= 1:
        inferred_key = next(iter(explicit_keys), None)
        explicit_units = {number: unit for number, (unit, _key) in explicit_candidates.items()}

    series_key = identity.series_key or inferred_key
    series_name = identity.series_name
    if series_name is None and series_key is not None:
        series_name = series_key

    units = sorted(
        {**explicit_units, **direct_units}.values(),
        key=lambda unit: (unit.ordinal is None, unit.ordinal or 0, unit.number),
    )
    return SeriesContext(series_name, identity.ordinal, tuple(units))


def render_series_units_section(context: SeriesContext | None) -> str:
    if context is None:
        return ""
    lines = ["### Later open units in this series", ""]
    if context.series_name is not None and context.ordinal is not None:
        lines.extend([f"This issue is unit {context.ordinal} of `{context.series_name}`.", ""])
    elif context.series_name is not None:
        lines.extend([f"This issue belongs to the `{context.series_name}` series.", ""])
    else:
        lines.extend(["This issue's body lists later units of its series.", ""])
    if context.later_units:
        lines.extend(["Later open units:", ""])
        lines.extend(f"- #{unit.number} — {unit.title}" for unit in context.later_units)
    else:
        lines.append("No later units of this series are open.")
    return "\n".join(lines) + "\n"


def render_production_caller_rule(context: SeriesContext | None) -> str:
    lead = (
        "**Name the production caller.** For every new public function, method, or\n"
        "  class this diff adds, name the specific `src/` call site that invokes it."
    )
    if context is None:
        return (
            lead
            + '\n  "Tested but never called" is a blocking (Important-or-higher) finding, not\n'
            + "  a Minor one, even when the probe below stayed silent."
        )
    return (
        lead
        + '\n  "Tested but never called" is a blocking (Important-or-higher) finding, not\n'
        + "  a Minor one, even when the probe below stayed silent, unless a later open unit "
        + "of the same series names it as something that unit will call or adopt.\n"
        + "  When relying on that exception, the reviewer must cite that issue number "
        + "next to the name.\n"
        + "  A name no later open unit claims stays blocking."
    )
