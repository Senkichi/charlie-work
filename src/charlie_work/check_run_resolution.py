from __future__ import annotations

import re
from typing import Any

from .checks import _ACTIONS_RUN_LINK_RE

_CHECK_RUN_LINK_RE = re.compile(r"/runs/(\d+)(?:[?#].*)?$")


def _check_run_id_from_link(link: str | None) -> int | None:
    if not link:
        return None
    match = _CHECK_RUN_LINK_RE.search(link)
    if not match:
        return None
    return int(match.group(1))


def _run_id_from_check_run_output(payload: dict[str, Any] | None) -> int | None:
    if not isinstance(payload, dict):
        return None
    output = payload.get("output")
    if not isinstance(output, dict):
        return None
    for key in ("summary", "text", "title"):
        value = output.get(key)
        if not isinstance(value, str):
            continue
        match = _ACTIONS_RUN_LINK_RE.search(value)
        if match:
            return int(match.group(1))
    return None


def _check_suite_id_from_payload(payload: dict[str, Any] | None) -> int | None:
    if not isinstance(payload, dict):
        return None
    suite = payload.get("check_suite")
    if not isinstance(suite, dict):
        return None
    suite_id = suite.get("id")
    if isinstance(suite_id, bool) or not isinstance(suite_id, int):
        return None
    return suite_id


def _run_id_for_check_suite(
    workflow_runs: list[dict[str, Any]] | None, check_suite_id: int
) -> int | None:
    if not isinstance(workflow_runs, list):
        return None
    for run in workflow_runs:
        if not isinstance(run, dict):
            continue
        run_suite_id = run.get("check_suite_id")
        if isinstance(run_suite_id, bool) or not isinstance(run_suite_id, int):
            continue
        if run_suite_id != check_suite_id:
            continue
        run_id = run.get("id")
        if isinstance(run_id, int) and not isinstance(run_id, bool):
            return run_id
    return None
