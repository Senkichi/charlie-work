from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .atomic_write import write_json_atomic


@dataclass(frozen=True)
class ReviewDecision:
    decision: str | None
    reviewed_head_sha: str | None
    recorded_at: str | None
    source_round: int | None
    stale: bool
    missing: bool


def _read_review_decision_payload(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _existing_round_numbers(rounds_dir: Path) -> list[int]:
    if not rounds_dir.is_dir():
        return []
    numbers: list[int] = []
    for entry in rounds_dir.iterdir():
        if entry.is_dir() and entry.name.startswith("round-"):
            suffix = entry.name[len("round-") :]
            if suffix.isdigit():
                numbers.append(int(suffix))
    return numbers


def _round_history_entries(
    rounds_dir: Path,
    fallback_decision: Mapping[str, Any] | None = None,
) -> list[tuple[int, dict[str, Any]]]:
    numbers = sorted(_existing_round_numbers(rounds_dir))
    entries: list[tuple[int, dict[str, Any]]] = []
    for number in numbers:
        payload = _read_review_decision_payload(
            rounds_dir / f"round-{number}" / "review-decision.json"
        )
        if payload is not None:
            entries.append((number, payload))
    if not entries:
        if fallback_decision is not None:
            return [(1, dict(fallback_decision))]
        return []
    return entries


def _write_json_atomic(path: Path, value: Any) -> None:
    write_json_atomic(path, value)


_ROUND_COMPARE_KEYS = ("decision", "summary", "required_changes", "reviewed_head_sha")


def _next_round_number(rounds_dir: Path, decision_payload: Mapping[str, Any]) -> int:
    highest = max(_existing_round_numbers(rounds_dir), default=0)
    if highest == 0:
        return 1
    prior_decision = _read_review_decision_payload(
        rounds_dir / f"round-{highest}" / "review-decision.json"
    )
    is_retry = prior_decision is not None and all(
        prior_decision.get(key) == decision_payload.get(key) for key in _ROUND_COMPARE_KEYS
    )
    return highest if is_retry else highest + 1


def record_decision(
    pr_dir: Path,
    verdict_payload: Mapping[str, Any],
    head_sha: str | None,
    *,
    archive_round: bool = True,
) -> ReviewDecision:
    payload = dict(verdict_payload)
    if head_sha is not None:
        payload["reviewed_head_sha"] = head_sha

    if archive_round:
        rounds_dir = pr_dir / "rounds"
        round_number = _next_round_number(rounds_dir, payload)
        round_path = rounds_dir / f"round-{round_number}" / "review-decision.json"
        _write_json_atomic(round_path, payload)

    flat_path = pr_dir / "review-decision.json"
    _write_json_atomic(flat_path, payload)

    return review_decision(pr_dir, pr_state=None, current_head_sha=head_sha)


_TERMINAL_DECISIONS = ("approved", "request_changes", "blocked")


def classify_verdict_void(
    decision: Any, reviewed_head_sha: Any, live_head_sha: Any, *, force: bool = False
) -> tuple[bool, bool]:
    is_terminal = decision in _TERMINAL_DECISIONS
    stale_head = reviewed_head_sha is None or reviewed_head_sha != live_head_sha
    return is_terminal and (force or stale_head), (force and is_terminal and not stale_head)


def force_voided_event_payload(
    live_decision: Mapping[str, Any],
    pr_number: Any,
    issue_number: Any,
    head_sha: Any,
) -> dict[str, Any]:
    return {
        "pr_number": pr_number,
        "issue_number": issue_number,
        "voided_decision": live_decision.get("decision"),
        "voided_reviewed_head_sha": live_decision.get("reviewed_head_sha"),
        "verdict_provenance": live_decision.get("verdict_provenance"),
        "head_sha": head_sha,
    }


def resolve_decision_payload(pr_dir: Path) -> dict[str, Any]:
    payload = _read_review_decision_payload(pr_dir / "review-decision.json")
    if payload is None:
        entries = _round_history_entries(pr_dir / "rounds")
        if entries:
            payload = entries[-1][1]
    if payload is None:
        return {"decision": "missing"}
    return payload


def review_decision(
    pr_dir: Path,
    pr_state: Mapping[str, Any] | None,
    current_head_sha: str | None,
) -> ReviewDecision:
    del pr_state

    flat_path = pr_dir / "review-decision.json"
    payload = _read_review_decision_payload(flat_path)
    source_round: int | None = None

    if payload is None:
        rounds_dir = pr_dir / "rounds"
        entries = _round_history_entries(rounds_dir)
        if entries:
            source_round, payload = entries[-1]

    if payload is None:
        return ReviewDecision(
            decision=None,
            reviewed_head_sha=None,
            recorded_at=None,
            source_round=None,
            stale=False,
            missing=True,
        )

    decision_value = payload.get("decision")
    reviewed_head_sha = payload.get("reviewed_head_sha")
    recorded_at = payload.get("recorded_at")
    stale = reviewed_head_sha is None or reviewed_head_sha != current_head_sha

    return ReviewDecision(
        decision=decision_value if isinstance(decision_value, str) else None,
        reviewed_head_sha=reviewed_head_sha if isinstance(reviewed_head_sha, str) else None,
        recorded_at=recorded_at if isinstance(recorded_at, str) else None,
        source_round=source_round,
        stale=stale,
        missing=False,
    )


AUTHORED_VERDICT_PROVENANCES: frozenset[str] = frozenset(
    {
        "fresh_llm_review",
        "stranded_reconciliation",
        "rescue_review",
        "operator_manual",
    }
)


def human_decision_marker_match(
    required_changes: Iterable[Any],
    markers: Iterable[str],
) -> tuple[str, str] | None:
    normalized_markers = [marker.strip().lower() for marker in markers if marker.strip()]
    for item in required_changes:
        text = str(item).lower()
        for marker in normalized_markers:
            if marker in text:
                return str(item), marker
    return None


def reclassify_human_call_verdict(
    decision: str,
    required_changes: Iterable[Any],
    *,
    markers: Iterable[str],
    verdict_provenance: str,
    operator_released_head: bool = False,
) -> tuple[str, tuple[str, str] | None]:
    match = None
    if (
        decision == "request_changes"
        and verdict_provenance in AUTHORED_VERDICT_PROVENANCES
        and not operator_released_head
    ):
        match = human_decision_marker_match(required_changes, markers)
    if match is not None:
        return "blocked", match
    return decision, None
