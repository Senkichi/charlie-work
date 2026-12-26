from __future__ import annotations

from typing import Any

from charlie_work import local_suite_runner


def _local_gate_read_current_result(
    self,
    paths: local_suite_runner.SuiteGatePaths,
    gate_head: Any,
) -> dict[str, Any] | None:
    result = local_suite_runner.read_gate_result(paths)
    if result is not None and result.get("head_sha") != gate_head:
        return None
    return result
