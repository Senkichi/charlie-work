from __future__ import annotations

from typing import Any

import charlie_work.workflow as _wf
from charlie_work import host_routing

UNAUTHORIZED_MERGE_FOREIGN_KEY = "unauthorized_merge_foreign"


def _apply_unauthorized_merge_baseline(
    self, candidates: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    import logging

    logger = logging.getLogger(__name__)
    key = _wf.UNAUTHORIZED_MERGE_BASELINE_KEY

    def _suppressed(baseline: Any) -> set[int]:
        if not isinstance(baseline, dict):
            return set()
        raw = baseline.get("pre_existing_prs") or []
        return {int(n) for n in raw if isinstance(n, int) and not isinstance(n, bool)}

    def _acked(ack_map: Any) -> set[int]:
        if not isinstance(ack_map, dict):
            return set()
        out: set[int] = set()
        for n in ack_map:
            try:
                out.add(int(n))
            except (TypeError, ValueError):
                continue
        return out

    state = _wf.load_state_locked(self.paths.state_file)
    if isinstance(state.get(key), dict):
        pre_existing = _suppressed(state.get(key))
        acknowledged = _acked(state.get(_wf.UNAUTHORIZED_MERGE_ACK_KEY))
        return [
            c for c in candidates if c["pr"] not in pre_existing and c["pr"] not in acknowledged
        ]

    pre_existing_now = sorted({int(c["pr"]) for c in candidates})

    if self.dry_run:
        logger.info(
            "DRY-RUN: unauthorized-merge tripwire would arm with %d pre-existing "
            "uncovered merge(s); not persisting",
            len(pre_existing_now),
        )
        return []

    with _wf.state_lock(self.paths.state_file):
        locked = _wf.load_state(self.paths.state_file)
        if isinstance(locked.get(key), dict):
            pre_existing = _suppressed(locked.get(key))
            acknowledged = _acked(locked.get(_wf.UNAUTHORIZED_MERGE_ACK_KEY))
            return [
                c
                for c in candidates
                if c["pr"] not in pre_existing and c["pr"] not in acknowledged
            ]
        locked[key] = {
            "armed_at": _wf.utc_now(),
            "pre_existing_prs": pre_existing_now,
        }
        locked = self._record_event(
            locked,
            "unauthorized_merge_baseline_armed",
            {
                "pre_existing_count": len(pre_existing_now),
                "pre_existing_prs": pre_existing_now,
            },
        )
        _wf.save_state(self.paths.state_file, locked)

    logger.warning(
        "unauthorized-merge tripwire armed: %d pre-existing uncovered merge(s) "
        "recorded as baseline and will not be reported again (%s)",
        len(pre_existing_now),
        ", ".join(f"#{n}" for n in pre_existing_now) or "none",
    )
    return []


def _drop_foreign_unauthorized_merge_findings(
    self, reported: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    def _remembered(record: Any) -> set[int]:
        if not isinstance(record, dict):
            return set()
        out: set[int] = set()
        for n in record:
            try:
                out.add(int(n))
            except (TypeError, ValueError):
                continue
        return out

    if self.config.dispatch.host is None or not reported:
        return reported
    key = UNAUTHORIZED_MERGE_FOREIGN_KEY
    remembered = _remembered(_wf.load_state_locked(self.paths.state_file).get(key))
    kept, proven = host_routing.drop_foreign_findings(self, reported, remembered)
    if not proven:
        return kept
    with _wf.state_lock(self.paths.state_file):
        locked = _wf.load_state(self.paths.state_file)
        record = locked.get(key)
        if not isinstance(record, dict):
            record = {}
        proven_at = _wf.utc_now()
        for pr, issue in proven.items():
            record[str(pr)] = {"issue": issue, "proven_at": proven_at}
        locked[key] = record
        for pr, issue in proven.items():
            locked = self._record_event(
                locked,
                "unauthorized_merge_foreign_dropped",
                {"pr": pr, "issue": issue},
            )
        self.write_gate.save_state(locked)
    return kept
