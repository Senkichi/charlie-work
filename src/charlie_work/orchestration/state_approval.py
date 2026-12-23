from __future__ import annotations

from pathlib import Path
from typing import Any

from charlie_work.janitor import DiffContentSignature
from charlie_work.review_decision import ReviewDecision, record_decision
from charlie_work.state import StateLockBusy
import charlie_work.workflow as _wf


def _update_approval_head(
    self,
    pr_number: int,
    decision: dict[str, Any],
    new_head: str,
    old_head: str | None = None,
    *,
    issue_number: int | None = None,
    tier: str = "verified-sync",
    new_patch_id: str | None = None,
    new_signature: DiffContentSignature | None = None,
) -> bool:
    decision_path = self.paths.prs / f"pr-{pr_number}" / "review-decision.json"
    expected_decision_value = decision.get("decision")

    with _wf.state_lock(self.paths.state_file):
        current_decision = self._review_decision(pr_number)
        decision_changed = current_decision.get("decision") != expected_decision_value
        head_changed = (
            old_head is not None and current_decision.get("reviewed_head_sha") != old_head
        )
        if decision_changed or head_changed:
            state = _wf.load_state(self.paths.state_file)
            state = self._record_event(
                state,
                "verdict_carry_forward_skipped_stale",
                {
                    "pr_number": pr_number,
                    "issue_number": issue_number,
                    "expected_decision": expected_decision_value,
                    "expected_reviewed_head_sha": old_head,
                    "on_disk_decision": current_decision.get("decision"),
                    "on_disk_reviewed_head_sha": current_decision.get("reviewed_head_sha"),
                    "attempted_new_head_sha": new_head,
                    "carry_forward_tier": tier,
                },
                level="warning",
            )
            _wf.save_state(self.paths.state_file, state)
            return False

        updated_decision = dict(current_decision)
        updated_decision["reviewed_head_sha"] = new_head
        updated_decision["carry_forward_tier"] = tier
        updated_decision["verdict_provenance"] = "carried_forward"
        if new_patch_id is not None:
            updated_decision["reviewed_patch_id"] = new_patch_id
        if new_signature is not None:
            updated_decision["reviewed_changed_lines"] = list(new_signature.changed_lines)
            updated_decision["reviewed_changed_files"] = sorted(new_signature.changed_files)
            updated_decision["reviewed_has_binary"] = new_signature.has_binary
        carried_forward: list[str] = list(updated_decision.get("carried_forward_from", []))
        if old_head is not None and old_head != new_head and old_head not in carried_forward:
            carried_forward.append(old_head)
        updated_decision["carried_forward_from"] = carried_forward
        record_decision(decision_path.parent, updated_decision, None, archive_round=False)

        if tier == "patch-id":
            event_kind = "verdict_carried_forward_clean_rebase"
        elif tier == "line-content":
            event_kind = "verdict_carried_forward_line_content"
        else:
            event_kind = "verdict_carried_forward_verified_sync"

        state = _wf.load_state(self.paths.state_file)
        pr_state = state["prs"].get(str(pr_number), {})
        state["prs"][str(pr_number)] = {
            **pr_state,
            "number": pr_number,
            "decision": pr_state.get("decision") or updated_decision.get("decision") or "approved",
            "status": pr_state.get("status") or updated_decision.get("decision") or "approved",
            "reviewed_head_sha": new_head,
            "reviewed_patch_id": new_patch_id
            if new_patch_id is not None
            else (
                pr_state.get("reviewed_patch_id")
                or updated_decision.get("reviewed_patch_id")
                or ""
            ),
            "carry_forward_tier": tier,
            "carried_forward_from": carried_forward,
        }
        state = self._record_event(
            state,
            event_kind,
            {
                "pr_number": pr_number,
                "issue_number": issue_number,
                "old_reviewed_head_sha": old_head,
                "new_head_sha": new_head,
                "patch_id": new_patch_id,
                "carry_forward_tier": tier,
                "carried_forward_from": carried_forward,
                "verdict_provenance": "carried_forward",
            },
        )
        _wf.save_state(self.paths.state_file, state)
    return True


def _refresh_pr_decision_cache(
    self, pr_number: int, decision: ReviewDecision, decision_path: Path
) -> None:
    decision_path_str = str(decision_path)
    with _wf.state_lock(self.paths.state_file):
        state = _wf.load_state(self.paths.state_file)
        pr_key = str(pr_number)
        if pr_key not in state["prs"]:
            return
        pr_state = state["prs"][pr_key]
        if (
            pr_state.get("decision") == decision.decision
            and pr_state.get("reviewed_head_sha") == decision.reviewed_head_sha
            and pr_state.get("decision_path") == decision_path_str
        ):
            return
        state["prs"][pr_key] = {
            **pr_state,
            "decision": decision.decision,
            "reviewed_head_sha": decision.reviewed_head_sha,
            "decision_path": decision_path_str,
        }
        self.write_gate.save_state(state)


def _stamp_mention_rearm(
    self,
    state: dict[str, Any],
    newly_rearmed: list[int],
) -> dict[str, Any]:
    for issue_number in newly_rearmed:
        _ra_key = str(issue_number)
        _ra_entry = state["issues"].get(_ra_key, {})
        state["issues"][_ra_key] = {
            **_ra_entry,
            "number": issue_number,
            "mention_rearmed_at": _wf.utc_now(),
        }
    if newly_rearmed:
        state = self.write_gate.append_event(
            state,
            "dispatch_merged_pr_mention_rearmed",
            {"issue_numbers": sorted(newly_rearmed)},
        )
        self.write_gate.save_state(state)
    return state


def _record_unauthorized_merge_skip(self, exc: Exception) -> None:
    import logging

    logger = logging.getLogger(__name__)
    reason = str(exc) or exc.__class__.__name__
    logger.warning(
        "unauthorized-merge tripwire did not run this pass: %s "
        "(failing open; no findings will be reported until gh recovers)",
        reason,
    )
    if self.dry_run:
        return
    try:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state = self._record_event(
                state,
                "unauthorized_merge_check_skipped",
                {"reason": reason, "error_type": exc.__class__.__name__},
            )
            _wf.save_state(self.paths.state_file, state)
    except (OSError, ValueError, StateLockBusy) as write_exc:  # pragma: no cover
        logger.warning("could not record unauthorized_merge_check_skipped: %s", write_exc)


def _announce_unauthorized_merges(self, reported: list[dict[str, Any]]) -> None:
    import logging

    if not reported or self.dry_run:
        return

    logger = logging.getLogger(__name__)
    key = _wf.UNAUTHORIZED_MERGE_DETECTED_KEY
    try:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            record = state.get(key)
            if not isinstance(record, dict):
                record = {}
            fresh = [c for c in reported if str(c["pr"]) not in record]
            if not fresh:
                return
            detected_at = _wf.utc_now()
            for candidate in fresh:
                record[str(candidate["pr"])] = {
                    "detected_at": detected_at,
                    "issue": candidate.get("issue"),
                    "head": candidate.get("head"),
                    "decision": candidate.get("decision"),
                    "reviewed_head_sha": candidate.get("reviewed_head_sha"),
                    "live_head_sha": candidate.get("live_head_sha"),
                    "review_dispatch_enabled": candidate.get("review_dispatch_enabled"),
                    "coverage_check": candidate.get("coverage_check"),
                    "coverage_check_error": candidate.get("coverage_check_error"),
                    "coverage_reason": candidate.get("coverage_reason"),
                }
            state[key] = record
            for candidate in fresh:
                state = self._record_event(
                    state,
                    "unauthorized_merge_detected",
                    {
                        "pr": candidate["pr"],
                        "issue": candidate.get("issue"),
                        "head": candidate.get("head"),
                        "decision": candidate.get("decision"),
                        "reviewed_head_sha": candidate.get("reviewed_head_sha"),
                        "live_head_sha": candidate.get("live_head_sha"),
                        "review_dispatch_enabled": candidate.get("review_dispatch_enabled"),
                        "coverage_check": candidate.get("coverage_check"),
                        "coverage_check_error": candidate.get("coverage_check_error"),
                        "coverage_reason": candidate.get("coverage_reason"),
                    },
                )
            _wf.save_state(self.paths.state_file, state)
    except (OSError, ValueError) as exc:
        logger.warning("unauthorized-merge detection record not persisted: %s", exc)
        return

    logger.error(
        "unauthorized-merge tripwire: %d new uncovered merge(s) detected (%s); "
        "ack with `charlie tripwire ack <pr> --reason ...` once triaged",
        len(fresh),
        ", ".join(f"#{c['pr']}" for c in fresh),
    )
