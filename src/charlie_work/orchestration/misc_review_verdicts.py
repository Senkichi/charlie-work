from __future__ import annotations

import charlie_work.workflow as _wf
from datetime import datetime
from pathlib import Path
from typing import Any

from charlie_work.adapter_fate_profile import profile_for
from charlie_work.claude_code import _events_path
from charlie_work.budget_gates import budget_deferral
from charlie_work.devin_review_resume import resume_exec_rejected_review
from charlie_work.harnesses import REVIEWER_ADAPTER_KINDS
from charlie_work.process_utils import find_worker_terminal_status
from charlie_work.review_claim import DeployInterrupted, VerdictMissed, reap_key, step
from charlie_work.review_deploy_interruption import (
    deploy_interrupted_review,
    self_deploy_state_path,
)
from charlie_work.stalled_review_reap import (
    _detect_and_handle_stalled_reviews,
    _reap_completed_review_checkouts,
    _reap_orphaned_review_checkouts,
)
from charlie_work.verdict_parsing import (
    _extract_review_session_summary,
    _parse_review_verdict_from_events,
    _parse_review_verdict_from_files,
    _parse_review_verdict_from_log,
    _reviewer_session_metrics,
)
from charlie_work.worker import iter_workers
from charlie_work.worktree import review_checkout_kwargs


def _reap_review_verdicts(self, reviews_dir: Path) -> dict[str, Any]:
    def _release_reap_claim(self, pr_number: int, claim_key: str) -> None:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            ps = state["prs"].get(str(pr_number))
            if ps and ps.get("review_reaped_for") == claim_key:
                state["prs"][str(pr_number)] = {**ps, "review_reaped_for": None}
                # write-gate-exempt(issue=2110): same raw state write shape as the other review-reap sites in this module; no write_gate param.
                _wf.save_state(self.paths.state_file, state)

    def _reviewer_alive(reviews_dir: Path, pr_number: int) -> bool:
        return any(
            cur.issue_number == pr_number
            and cur.adapter_kind in REVIEWER_ADAPTER_KINDS
            and cur.is_alive()
            for cur in iter_workers(reviews_dir)
        )

    def _is_current_dead_session(reviews_dir: Path, w: Any) -> bool:
        for cur in iter_workers(reviews_dir):
            if (cur.adapter_kind, cur.issue_number, cur.pid, cur.started_at) == (
                w.adapter_kind,
                w.issue_number,
                w.pid,
                w.started_at,
            ):
                return not cur.is_alive()
        return False

    def _reap_dead_reviewer(
        self: Any,
        w: Any,
        pr_number: int,
        pr_state: dict[str, Any],
        reviews_dir: Path,
        recorded: list[dict[str, Any]],
        missed: list[dict[str, Any]],
    ) -> bool:
        issue_number = pr_state.get("issue_number")
        verdict_source = "log"
        verdict = _parse_review_verdict_from_log(Path(w.log_path))
        if verdict is None:
            events_path = _events_path(reviews_dir, pr_number, review=True)
            verdict_source = "events"
            verdict = _parse_review_verdict_from_events(events_path, started_at=w.started_at)
        if verdict is None:
            file_hit = _parse_review_verdict_from_files(
                Path(w.log_path),
                self.paths.prs / f"pr-{pr_number}",
                w.started_at,
            )
            if file_hit is not None:
                verdict, file_source = file_hit
                verdict_source = f"file:{file_source}"
        if verdict is None and resume_exec_rejected_review(self, w, pr_number, reviews_dir):
            return True
        deployed_at = (
            deploy_interrupted_review(w.started_at, self_deploy_state_path())
            if verdict is None
            else None
        )
        if deployed_at is not None:
            with _wf.state_lock(self.paths.state_file):
                state = _wf.load_state(self.paths.state_file)
                ps = state["prs"].get(str(pr_number), {})
                change = step(ps, DeployInterrupted())
                state["prs"][str(pr_number)] = change.over(ps)
                # write-gate-exempt(issue=2103): same raw state write shape as the other review-reap sites in this module; no write_gate param.
                state = _wf.append_event(
                    state,
                    "review_interrupted_by_deploy",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "pid": w.pid,
                        "started_at": w.started_at,
                        "deployed_at": deployed_at,
                    },
                    state_path=self.paths.state_file,
                )
                # write-gate-exempt(issue=2103): same raw state write shape as the other review-reap sites in this module; no write_gate param.
                _wf.save_state(self.paths.state_file, state)
            _wf.remove_review_checkout(
                self.repo_root,
                pr_number,
                reviews_dir=reviews_dir,
                **review_checkout_kwargs(
                    reviews_dir,
                    self._layout.review_checkouts,
                    self._layout.legacy_review_checkouts,
                ),
            )
            w.reap_sidecar(reviews_dir)
            return True
        if verdict is None:
            pr_state_dict = pr_state
            already_posted = pr_state_dict.get("review_miss_summary_posted") or pr_state_dict.get(
                "review_turn_limit_summary_posted"
            )
            if not already_posted:
                events_path = _events_path(reviews_dir, pr_number, review=True)
                max_turns = self.config.review_dispatch.review_max_turns
                terminal = find_worker_terminal_status(reviews_dir, pr_number)
                exit_code = terminal.get("exit_code") if terminal else None
                profile = profile_for(w.adapter_kind)
                harness_matcher = (
                    profile.harness_auth_evidence
                    if self.config.fleet.harness_auth_block_enabled and profile is not None
                    else None
                )
                outcome = _extract_review_session_summary(
                    events_path,
                    Path(w.log_path),
                    max_turns,
                    session_limit_markers=self.config.runtime.session_limit_markers,
                    throttle_error_markers=self.config.runtime.throttle_error_markers,
                    quota_error_markers=self.config.runtime.quota_error_markers,
                    exit_code=exit_code,
                    harness_auth_evidence=harness_matcher,
                )
                if outcome is not None:
                    try:
                        if pr_state_dict.get("local") and issue_number is not None:
                            body_path = self.paths.prs / f"pr-{pr_number}" / "review-comment.md"
                            body_path.write_text(
                                f"{_wf.ORCHESTRATOR_COMMENT_MARKER}\n{outcome.text}",
                                encoding="utf-8",
                            )
                            self.gh.issue_comment(issue_number, body_path)
                        else:
                            self._comment_pr(pr_number, outcome.text)
                    except Exception:
                        pass
                    with _wf.state_lock(self.paths.state_file):
                        state = _wf.load_state(self.paths.state_file)
                        ps = state["prs"].get(str(pr_number), {})
                        miss_change = step(ps, VerdictMissed(outcome.reason))
                        state["prs"][str(pr_number)] = {**ps, **miss_change.fields}
                        state = _wf.append_event(
                            state,
                            "review_verdict_missed",
                            {
                                "pr_number": pr_number,
                                "issue_number": issue_number,
                                "reason": outcome.reason,
                                "turn_count": outcome.turn_count,
                                "tool_call_count": outcome.tool_call_count,
                                "cause": outcome.terminating_cause,
                                **(
                                    {"harness_auth_evidence": outcome.harness_auth_evidence}
                                    if outcome.harness_auth_evidence is not None
                                    else {}
                                ),
                                "turn_limit_miss_streak": miss_change.streak,
                            },
                            state_path=self.paths.state_file,
                        )
                        _wf.save_state(self.paths.state_file, state)
                    missed.append(
                        {
                            "pr": pr_number,
                            "issue": issue_number,
                            "reason": outcome.reason,
                            "cause": outcome.terminating_cause,
                        }
                    )
                    if not _reviewer_alive(reviews_dir, pr_number):
                        _wf.remove_review_checkout(
                            self.repo_root,
                            pr_number,
                            reviews_dir=reviews_dir,
                            **review_checkout_kwargs(
                                reviews_dir,
                                self._layout.review_checkouts,
                                self._layout.legacy_review_checkouts,
                            ),
                        )
                    return True
            return False

        packet_head_sha = self._read_packet_head_oid(pr_number)
        session_metrics = _reviewer_session_metrics(
            _events_path(reviews_dir, pr_number, review=True), verdict_source
        )
        review_effort_arm = pr_state.get("review_effort_arm")
        review_effort_used = pr_state.get("review_effort_used")
        if review_effort_arm is not None or review_effort_used is not None:
            session_metrics = {
                **(session_metrics or {}),
                "review_effort_arm": review_effort_arm,
                "review_effort_used": review_effort_used,
            }
        if pr_state.get("local"):
            result = self.record_local_review(
                pr_number,
                verdict["decision"],
                summary=verdict["summary"],
                reviewed_head=packet_head_sha,
                required_changes=verdict["required_changes"],
                session_metrics=session_metrics,
                verdict_provenance="fresh_llm_review",
                verdict_source=verdict_source,
            )
        else:
            result = self.record_review(
                pr_number,
                verdict["decision"],
                summary=verdict["summary"],
                reviewed_head=packet_head_sha,
                required_changes=verdict["required_changes"],
                session_metrics=session_metrics,
                verdict_provenance="fresh_llm_review",
                verdict_source=verdict_source,
            )
        if result.ok:
            recorded.append(
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "decision": verdict["decision"],
                    "verdict_source": verdict_source,
                }
            )
        else:
            detail = result.message or "record_review failed"
            data = getattr(result, "data", None)
            reason = (data.get("reason") if isinstance(data, dict) else None) or (
                "record_review_refused"
            )
            with _wf.state_lock(self.paths.state_file):
                state = _wf.load_state(self.paths.state_file)
                state = _wf.append_event(
                    state,
                    "review_verdict_missed",
                    {
                        "pr_number": pr_number,
                        "issue_number": issue_number,
                        "reason": reason,
                        "detail": detail,
                    },
                    state_path=self.paths.state_file,
                )
                _wf.save_state(self.paths.state_file, state)
            missed.append(
                {
                    "pr": pr_number,
                    "issue": issue_number,
                    "reason": reason,
                    "detail": detail,
                }
            )
        return bool(result.ok)

    recorded: list[dict[str, Any]] = []
    missed: list[dict[str, Any]] = []

    for w in iter_workers(reviews_dir):
        if w.adapter_kind not in REVIEWER_ADAPTER_KINDS:
            continue
        if w.is_alive():
            continue

        pr_number = w.issue_number
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            pr_state = state["prs"].get(str(pr_number), {})
            if pr_state.get("review_dispatch_status") != "review_dispatch_dispatched":
                continue
            claim_key = reap_key(pr_state, w.started_at)
            if pr_state.get("review_reaped_for") == claim_key:
                continue
            if not _is_current_dead_session(reviews_dir, w):
                continue
            state["prs"][str(pr_number)] = {**pr_state, "review_reaped_for": claim_key}
            # write-gate-exempt(issue=2110): same raw state write shape as the other review-reap sites in this module; no write_gate param.
            _wf.save_state(self.paths.state_file, state)

        settled = False
        try:
            settled = _reap_dead_reviewer(
                self, w, pr_number, pr_state, reviews_dir, recorded, missed
            )
        finally:
            if not settled:
                _release_reap_claim(self, pr_number, claim_key)

    return {"recorded": recorded, "missed": missed}


def _run_review_reap_sweeps(self, resolved_now: datetime) -> dict[str, Any]:
    if self.dry_run or budget_deferral(self, "review_reap") is not None:
        return {
            "verdict_result": {"recorded": [], "missed": []},
            "reconciled_verdicts": [],
            "stalled": [],
            "reaped_checkouts": [],
            "orphaned_checkouts": [],
        }
    reviews_dir = self._layout.reviews_dir
    review_checkouts = self._layout.review_checkouts
    legacy_review_checkouts = self._layout.legacy_review_checkouts
    verdict_result = self._reap_review_verdicts(reviews_dir)
    reconciled_verdicts = self._reconcile_stranded_verdicts()
    stalled = _detect_and_handle_stalled_reviews(
        reviews_dir,
        self.paths.state_file,
        self.config,
        self.repo_root,
        write_gate=self.write_gate,
        now=resolved_now,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
    )
    reaped_checkouts = _reap_completed_review_checkouts(
        self.repo_root,
        reviews_dir,
        self.paths.state_file,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
    )
    orphaned_checkouts = _reap_orphaned_review_checkouts(
        self.gh,
        self.repo_root,
        reviews_dir,
        self.paths.state_file,
        self.config,
        write_gate=self.write_gate,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
        checkout_scan_roots=self._layout.review_checkout_scan_roots(),
    )
    return {
        "verdict_result": verdict_result,
        "reconciled_verdicts": reconciled_verdicts,
        "stalled": stalled,
        "reaped_checkouts": reaped_checkouts,
        "orphaned_checkouts": orphaned_checkouts,
    }
