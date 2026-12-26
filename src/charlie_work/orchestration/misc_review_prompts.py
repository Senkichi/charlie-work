from __future__ import annotations

from pathlib import Path
from typing import Any

import charlie_work.workflow as _wf
from charlie_work import review_interdiff
from charlie_work.rework_prompts import _render_round_findings, _round_history_entries


def _build_prior_review_section(
    self,
    pr_dir: Path,
    prior_decision: dict[str, Any],
    new_head_sha: str | None,
) -> str:
    def _discard_stale_interdiff() -> None:
        try:
            (pr_dir / "interdiff.patch").unlink(missing_ok=True)
        except OSError:
            pass

    def _emit_interdiff_fallback(reason: str) -> None:
        payload: dict[str, Any] = {
            "pr_number": (
                int(pr_dir.name.removeprefix("pr-"))
                if pr_dir.name.startswith("pr-") and pr_dir.name[3:].isdigit()
                else None
            ),
            "prior_head_sha": prior_head_sha,
            "new_head_sha": new_head_sha,
            "reason": reason,
        }
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            state = self._record_event(state, "review_interdiff_fallback", payload)
            # write-gate-exempt(issue=2837): the same raw state write shape as review()'s packet-block events -- a packet-build-time diagnostic outside any in-flight lane.
            _wf.save_state(self.paths.state_file, state)

    rounds_dir = pr_dir / "rounds"
    entries = _round_history_entries(
        rounds_dir,
        fallback_decision=(
            prior_decision if review_interdiff.has_terminal_decision(prior_decision) else None
        ),
    )
    if not entries:
        return ""

    latest_decision = entries[-1][1]
    prior_head_sha = latest_decision.get("reviewed_head_sha")
    same_head = bool(prior_head_sha) and prior_head_sha == new_head_sha
    round_word = "round" if len(entries) == 1 else "rounds"

    lines = ["", f"## Prior review{' (same head)' if same_head else ''}", ""]
    if same_head:
        lines.append(
            f"A prior review of this head (`{prior_head_sha}`) recorded decision "
            f"**{latest_decision.get('decision') or 'unknown'}**. The diff has not "
            "changed since that review. Findings from every prior "
            f"{round_word} are listed below, oldest first -- verify whether "
            "each still applies or whether the verdict was corrected (e.g. "
            "by an operator hand-edit)."
        )
    else:
        lines.append(
            f"This PR has {len(entries)} prior review {round_word}. Findings "
            "from EVERY round are listed below, oldest first -- a finding "
            "raised in an earlier round is still in scope even if a later "
            "round's summary did not repeat it."
        )
    lines.append("")

    for round_number, round_decision in entries:
        decision_label = round_decision.get("decision") or "unknown"
        round_head = round_decision.get("reviewed_head_sha") or "unknown"
        lines.append(f"### Round {round_number} (decision: {decision_label}, head `{round_head}`)")
        lines.append("")
        findings = _render_round_findings(round_decision)
        lines.append(findings if findings else "_No findings recorded for this round._")
        lines.append("")

    lines.append(
        "The findings above come from the orchestrator's own reviewer, "
        "across every round. They are not necessarily the only ones -- "
        "a human or a peer agent may have posted verified findings as "
        "PR comments, review bodies, or inline review threads. Read the "
        "PR's review comments and review threads on GitHub before you "
        "start, and address what you find there too."
    )
    lines.append("")

    if same_head:
        _discard_stale_interdiff()
        lines.append(
            "No interdiff is needed -- the head is unchanged. Re-examine "
            "the full diff and confirm or overturn the prior verdict."
        )
        lines.append("")
        return "\n".join(lines)

    interdiff_path = pr_dir / "interdiff.patch"
    fallback_reason: str | None = None
    if self.config.review_dispatch.incremental_review:
        inputs = review_interdiff.load_incremental_inputs(pr_dir, entries)
        fallback_reason = inputs.fallback_reason
        if inputs.usable:
            built = review_interdiff.build_pr_interdiff(inputs.prior_diff, inputs.new_diff)
            prior_round = entries[-1][0]
            if built.text:
                interdiff_path.write_text(built.text, encoding="utf-8")
                lines.append(
                    f"PR-relative interdiff (files whose changes differ from round "
                    f"{prior_round}): `{interdiff_path}` ({built.file_count} file(s), "
                    f"{built.line_count} lines). Verify the findings above are "
                    "addressed there first."
                )
            else:
                _discard_stale_interdiff()
                lines.append(
                    f"No file's patch changed between round {prior_round} and this "
                    "head (the moved head is base-merge noise only)."
                )
            if built.unchanged:
                unchanged_list = ", ".join(f"`{name}`" for name in built.unchanged)
                lines.append(
                    f"Files unchanged since round {prior_round} (keep the "
                    f"round-{prior_round} assessment; open one only if a changed "
                    f"file affects it): {unchanged_list}."
                )
            if built.removed:
                removed_list = ", ".join(f"`{name}`" for name in built.removed)
                lines.append(
                    f"Files removed from the PR since round {prior_round}: {removed_list}."
                )
            lines.append("")
            return "\n".join(lines)
    if fallback_reason is not None:
        _emit_interdiff_fallback(fallback_reason)
    interdiff_text = None
    if prior_head_sha and new_head_sha:
        interdiff_text = self.gh.compare_diff(str(prior_head_sha), str(new_head_sha))
    if interdiff_text and interdiff_text.strip():
        interdiff_path.write_text(interdiff_text, encoding="utf-8")
        lines.append(
            f"Interdiff (most recent reviewed head to this head): `{interdiff_path}`. "
            "Verify the findings above are addressed there first -- but the "
            "full diff remains authoritative; findings outside the interdiff "
            "are still in scope."
        )
    else:
        _discard_stale_interdiff()
        lines.append(
            "Prior-head comparison was unavailable (rebase, divergence, or an "
            "API error) -- no interdiff could be generated. Review the full "
            "diff as usual, with the findings above in mind."
        )
    lines.append("")
    return "\n".join(lines)


def _write_rework_prompt(
    self, pr: dict[str, Any], issue_number: int | None, dispatch_note: str
) -> Path:
    return _wf._write_rework_prompt(
        self.paths.state_file,
        pr,
        issue_number,
        dispatch_note,
        self.config,
        repo_root=self.repo_root,
    )
