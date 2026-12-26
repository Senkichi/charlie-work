from __future__ import annotations

from typing import Any

from charlie_work.check_run_resolution import (
    _check_run_id_from_link,
    _check_suite_id_from_payload,
    _run_id_for_check_suite,
    _run_id_from_check_run_output,
)
from charlie_work.checks import _CheckClassification, _classify_check_run


def _enrich_checks_run_ids(
    self, checks: list[dict[str, Any]] | None, required: tuple[str, ...]
) -> list[dict[str, Any]]:
    if not checks or not required:
        return list(checks or [])
    required_set = set(required)
    enriched: list[dict[str, Any]] = []
    for check in checks:
        name = str(check.get("name") or "")
        if name in required_set and not isinstance(check.get("runId"), int):
            classification = _classify_check_run(check)
            if classification in {
                _CheckClassification.FAIL,
                _CheckClassification.CANCELLED,
                _CheckClassification.INFRA,
            }:
                check_run_id = _check_run_id_from_link(check.get("link"))
                if check_run_id is not None:
                    resolved = self._resolve_run_id_via_check_run(check_run_id)
                    if resolved is not None:
                        check = {**check, "runId": resolved}
        enriched.append(check)
    return enriched


def _resolve_run_id_via_check_run(self, check_run_id: int) -> int | None:
    payload = self.gh.check_run(check_run_id)
    run_id = _run_id_from_check_run_output(payload)
    if run_id is not None:
        return run_id
    suite_id = _check_suite_id_from_payload(payload)
    if suite_id is None:
        return None
    runs = self.gh.workflow_runs_for_check_suite(suite_id)
    return _run_id_for_check_suite(runs, suite_id)
