"""Reuse a passing suite result at the local merge gate (#2125).

Split out of ``local_merge_gate.py`` (shrink-only file-size ratchet). The
pure keying/fail-closed decision is ``local_suite_runner.reusable_gate_result``;
this is the one ``OrchestratorApp`` delegate that acts on it.
"""

from __future__ import annotations

from typing import Any

from charlie_work import local_suite_runner
from charlie_work.local_gate import apply as local_gate_apply
from charlie_work.local_gate import gather as local_gate_gather
from charlie_work.local_gate.decide import decide_claim
from charlie_work.local_gate.model import GateClaim, decode_gate


def _local_gate_try_reuse(
    self,
    pr_key: str,
    record: dict[str, Any],
    entry: dict[str, Any],
    branch: str,
    base_ref: str,
    decision: dict[str, Any],
    argv: list[str],
    reason: str,
    gate_head: str | None,
    gate_base: str | None,
) -> bool | None:
    """Settle the gate from a prior passing result, or return None to launch.

    Must run before ``launch_suite_gate``, which scrubs the prior result. A
    passing suite for this exact (head, base) pair settles through the normal
    gather/decide/apply path: no new suite process, same drift check, same
    merge bookkeeping.
    """
    paths = local_suite_runner.suite_gate_paths(self.paths.dispatches, int(pr_key))
    reused = local_suite_runner.reusable_gate_result(
        paths, head_sha=gate_head, base_sha=gate_base, suite_argv=argv
    )
    if reused is None:
        return None
    pr_number = int(pr_key)
    self._local_gate_event(
        "local_merge_gate_result_reused",
        {
            "pr_number": pr_number,
            "issue_number": int(record.get("issue_number") or pr_number),
            "head_sha": gate_head,
            "base_sha": gate_base,
            "argv": list(argv),
            "ended_at": reused.get("ended_at"),
            "duration_seconds": reused.get("duration_seconds"),
            "reason": reason,
        },
    )
    entry["reused_result"] = True
    record = {
        **record,
        "local_suite_head": gate_head,
        "local_suite_base_sha": gate_base,
        "local_suite_argv": list(argv),
    }
    claim = GateClaim(
        pid=None,
        process_start_time=None,
        started_at=None,
        log=None,
        gate_dir=None,
        head=gate_head,
        base_sha=gate_base,
        argv=tuple(argv),
    )
    facts = local_gate_gather.gather_reused(
        pr_number=pr_number,
        claim=claim,
        counters=decode_gate(record).counters,
        result=reused,
        paths=paths,
        repo_root=self.repo_root,
        base_ref=base_ref,
    )
    step = decide_claim(facts)
    return local_gate_apply.apply_claim_step(
        self,
        pr_key=pr_key,
        record=record,
        entry=entry,
        branch=branch,
        base_ref=base_ref,
        decision=decision,
        facts=facts,
        step=step,
        paths=paths,
    )
