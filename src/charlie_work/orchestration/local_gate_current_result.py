"""Epoch-filtered suite-result read at the local merge gate (#3337).

Split out of ``local_merge_gate.py`` (shrink-only file-size ratchet). The
wrapper writes ``suite-result.json`` and then exits, so a result can land
between ``_local_gate_poll``'s first result read and its liveness probes;
both reads must apply the identical ``head_sha`` epoch filter, so the filter
lives here as the single ``OrchestratorApp`` delegate both sites call.
"""

from __future__ import annotations

from typing import Any

from charlie_work import local_suite_runner


def _local_gate_read_current_result(
    self,
    paths: local_suite_runner.SuiteGatePaths,
    gate_head: Any,
) -> dict[str, Any] | None:
    """A ``suite-result.json`` belonging to this gate epoch, else None.

    Single owner of the epoch filter both of ``_local_gate_poll``'s reads
    apply: an artifact whose ``head_sha`` is not the head under test is an
    earlier epoch's leftover -- never resolves this claim.
    """
    result = local_suite_runner.read_gate_result(paths)
    if result is not None and result.get("head_sha") != gate_head:
        return None
    return result
