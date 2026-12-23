from __future__ import annotations

from typing import Any, Iterable, Mapping

DECISIONS = ("approved", "request_changes", "blocked")

MERGE_EVENT_KINDS = frozenset(
    {
        "merge_succeeded",
        "finalize_externally_merged",
        "reconcile",
    }
)

DISPATCH_EVENT_KINDS = frozenset(
    {
        "dispatch",
        "review_dispatch",
        "review_dispatch_claim",
    }
)

ESCALATED_SUFFIX = "_escalated"

NO_OUTCOME_STATEMENT = (
    "no outcome metric is derivable from the recorded event stream; the "
    "stopping rule cannot be met on activity metrics alone"
)

NOT_DERIVABLE: tuple[dict[str, str], ...] = ()


def _pr_of(payload: Mapping[str, Any], event: Mapping[str, Any]) -> int | None:
    for source in (payload, event):
        raw = source.get("pr_number") or source.get("pr")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return int(raw)
    return None


def _iter_arm_observations(
    event: Mapping[str, Any], metrics_key: str
) -> Iterable[tuple[int, str]]:
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return
    session_metrics = payload.get("session_metrics")
    if isinstance(session_metrics, dict) and metrics_key in session_metrics:
        pr = _pr_of(payload, event)
        value = session_metrics[metrics_key]
        if pr is not None and isinstance(value, str) and value:
            yield (pr, value)
    if metrics_key in payload:
        pr = _pr_of(payload, event)
        value = payload[metrics_key]
        if pr is not None and isinstance(value, str) and value:
            yield (pr, value)
    for value in payload.values():
        if not isinstance(value, list):
            continue
        for item in value:
            if not isinstance(item, dict) or metrics_key not in item:
                continue
            arm = item[metrics_key]
            pr = item.get("pr_number") or item.get("pr")
            if (
                isinstance(pr, (int, float))
                and not isinstance(pr, bool)
                and isinstance(arm, str)
                and arm
            ):
                yield (int(pr), arm)


def _merge_prs(event: Mapping[str, Any]) -> set[int]:
    if event["kind"] not in MERGE_EVENT_KINDS:
        return set()
    payload = event.get("payload") or {}
    if not isinstance(payload, dict):
        return set()
    if event["kind"] == "reconcile" and payload.get("kind") != "merged_outside_orchestrator":
        return set()
    prs: set[int] = set()
    single = _pr_of(payload, event)
    if single is not None:
        prs.add(single)
    for raw in payload.get("pr_numbers") or ():
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            prs.add(int(raw))
    return prs


def _dispatch_prs(event: Mapping[str, Any], issue_to_prs: Mapping[int, set[int]]) -> set[int]:
    payload = event.get("payload") or {}
    if not isinstance(payload, dict):
        return set()
    prs: set[int] = set()
    if event["kind"] == "dispatch":
        for raw in payload.get("issue_numbers") or ():
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                prs |= issue_to_prs.get(int(raw), set())
        return prs
    if event["kind"] == "review_dispatch":
        for key in ("launched", "failed"):
            for raw in payload.get(key) or ():
                if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                    prs.add(int(raw))
        return prs
    for raw in payload.get("pr_numbers") or ():
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            prs.add(int(raw))
    for value in payload.values():
        if not isinstance(value, list):
            continue
        for item in value:
            if isinstance(item, dict):
                pr = item.get("pr_number") or item.get("pr")
                if isinstance(pr, (int, float)) and not isinstance(pr, bool):
                    prs.add(int(pr))
    return prs
