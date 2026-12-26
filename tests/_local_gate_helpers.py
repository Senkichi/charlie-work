from __future__ import annotations

import time
from typing import Any

from charlie_work import local_suite_runner
from charlie_work.workflow import OrchestratorApp


def wait_for_gate_result(
    app: OrchestratorApp, pr_number: int, timeout_seconds: float = 90
) -> dict[str, Any]:
    paths = local_suite_runner.suite_gate_paths(app.paths.dispatches, pr_number)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        result = local_suite_runner.read_gate_result(paths)
        if result is not None:
            return result
        time.sleep(0.1)
    raise AssertionError(f"suite result for pr-{pr_number} never appeared at {paths.result}")


def drive_merge_gate(
    app: OrchestratorApp, pr_number: int, timeout_seconds: float = 90
) -> list[dict[str, Any]]:
    launch = app._local_merge_approved()
    claim = next(
        (r for r in launch if r.get("pr") == pr_number),
        {},
    )
    if claim.get("outcome") == "suite_launched":
        wait_for_gate_result(app, pr_number, timeout_seconds)
    return app._local_merge_approved()
