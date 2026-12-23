from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from .atomic_write import write_text_atomic as _atomic_write_text
from .config import OrchestratorConfig
from .rescue_review import LEGACY_VACUOUS_SUMMARY
from .github import defang_closing_keywords
from .markdown_fence import fenced_block
from .paths import prompt_override_dirs
from .prompt_skills import active_prompt_variants
from .prompt_test_command import prompt_test_command_values
from .prompts import assert_rework_prompt_contracts, render_prompt
from .rework_closing_reference import append_required_closing_reference
from .selection_wrapper import worker_selection
from .review_decision import _round_history_entries  # noqa: F401  (re-exported)
from .review_decision import resolve_decision_payload
from .verdict_parsing import body_has_crash_signature


def _provenance_caveat_from_decision(decision: dict[str, Any] | None) -> str:
    if not isinstance(decision, dict):
        return ""
    caveat = decision.get("provenance_caveat")
    return caveat.strip() if isinstance(caveat, str) and caveat.strip() else ""


def _rework_prompt_search_dirs(
    config: OrchestratorConfig, repo_root: Path | None = None
) -> tuple[Path, ...]:
    return prompt_override_dirs(config, repo_root)


_EXTERNAL_FINDINGS_POINTER = (
    "## Also required: findings posted on the PR itself\n"
    "\n"
    "The findings above come from the orchestrator's own reviewer. They "
    "are not necessarily the only ones. A human or a peer agent may have "
    "posted verified findings as PR comments, review bodies, or inline "
    "review threads — none of which reach this brief. **Read the PR's "
    "review comments and review threads on GitHub before you start**, "
    "and address what you find there too.\n"
)


def _finish_required_changes_section(lines: list[str]) -> str:
    return "\n".join([*lines, _EXTERNAL_FINDINGS_POINTER])


_EXTERNAL_FINDINGS_SECTION_INTRO = (
    "## Findings posted on the PR itself\n"
    "\n"
    "These are verified findings a human or peer agent posted on the PR as "
    "comments, review bodies, or inline review threads -- separate from the "
    "reviewer's findings above. Address each of them too.\n"
)


def _render_external_findings_section(
    reviewer_lines: list[str], external_findings: list[str]
) -> str:
    lines = [*reviewer_lines, _EXTERNAL_FINDINGS_SECTION_INTRO]
    lines.extend(f"- {defang_closing_keywords(item)}" for item in external_findings)
    lines.append("")
    return "\n".join(lines)


_REQUIRED_CHANGES_TIER1_INTRO = "Address every item below."


def _render_required_changes_section(decision: dict[str, Any] | None) -> str:
    if not isinstance(decision, dict):
        return ""
    verdict = decision.get("decision")
    if verdict not in ("request_changes", "blocked"):
        return ""

    findings_channel = decision.get("findings_channel")

    raw_required_changes = decision.get("required_changes")
    pre_filter_changes = (
        [str(item).strip() for item in raw_required_changes if str(item).strip()]
        if isinstance(raw_required_changes, list)
        else []
    )
    changes = (
        [item for item in pre_filter_changes if not body_has_crash_signature(item)]
        if findings_channel == "external"
        else pre_filter_changes
    )
    raw_external = decision.get("external_findings")
    external_findings = (
        [
            stripped
            for item in raw_external
            if (stripped := str(item).strip()) and not body_has_crash_signature(stripped)
        ]
        if isinstance(raw_external, list)
        else []
    )
    new_shape = bool(external_findings)

    raw_summary = decision.get("summary")
    summary_text = raw_summary.strip() if isinstance(raw_summary, str) else ""
    if (
        findings_channel == "external"
        and pre_filter_changes
        and not changes
        and not external_findings
        and (not summary_text or summary_text == LEGACY_VACUOUS_SUMMARY)
    ):
        summary_text = ""

    if (
        not new_shape
        and summary_text
        and (summary_text == LEGACY_VACUOUS_SUMMARY or body_has_crash_signature(summary_text))
    ):
        summary_text = ""

    if findings_channel == "vacuous":
        lines = [
            "## Required changes",
            "",
            "**REVIEWER FINDINGS UNAVAILABLE.** No structured findings list "
            "and no summary were recorded for this verdict. This is NOT a "
            "signal that there is nothing to change — it means the findings "
            "did not make it into `review-decision.json`. Inspect the PR's "
            "review comments and review threads on GitHub directly before "
            "doing anything else.",
            "",
        ]
        return "\n".join(lines)

    if verdict == "request_changes" and findings_channel == "derived" and summary_text:
        lines = [
            "## Required changes",
            "",
            "The reviewer did not record a structured findings list for this "
            "verdict. This is their summary, rendered verbatim so it is not "
            "lost — treat it as the findings to address before this PR can "
            "be approved:",
            "",
            defang_closing_keywords(summary_text),
            "",
        ]
        if new_shape:
            return _render_external_findings_section(lines, external_findings)
        return _finish_required_changes_section(lines)

    if verdict == "request_changes" and changes:
        if findings_channel == "external":
            intro = (
                f"{_REQUIRED_CHANGES_TIER1_INTRO} These include the reviewer's "
                "own findings and verified findings posted on the PR itself as "
                "comments, review bodies, or inline review threads."
            )
        else:
            intro = (
                f"{_REQUIRED_CHANGES_TIER1_INTRO} These are the reviewer's structured "
                "findings — the authoritative list of what must change before this "
                "PR can be approved."
            )
        lines = [
            "## Required changes",
            "",
            intro,
            "",
        ]
        lines.extend(f"- {defang_closing_keywords(change)}" for change in changes)
        lines.append("")
        if new_shape:
            return _render_external_findings_section(lines, external_findings)
        return _finish_required_changes_section(lines)

    if verdict == "request_changes" and summary_text:
        lines = [
            "## Required changes",
            "",
            "The reviewer did not record a structured findings list for this "
            "verdict. This is their summary, rendered verbatim so it is not "
            "lost — treat it as the findings to address before this PR can "
            "be approved:",
            "",
            defang_closing_keywords(summary_text),
            "",
        ]
        if new_shape:
            return _render_external_findings_section(lines, external_findings)
        return _finish_required_changes_section(lines)

    if not changes and not summary_text:
        lines = [
            "## Required changes",
            "",
            "**REVIEWER FINDINGS UNAVAILABLE.** No structured findings list "
            "and no summary were recorded for this verdict. This is NOT a "
            "signal that there is nothing to change — it means the findings "
            "did not make it into `review-decision.json`. Inspect the PR's "
            "review comments and review threads on GitHub directly before "
            "doing anything else.",
            "",
        ]
        return "\n".join(lines)

    return ""


def _read_review_decision(decision_path: Path) -> dict[str, Any] | None:
    if not decision_path.exists():
        return None
    try:
        with decision_path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _is_verdict_newer_than_brief(decision_path: Path, brief_path: Path) -> bool:
    if not decision_path.exists() or not brief_path.exists():
        return False
    return decision_path.stat().st_mtime_ns > brief_path.stat().st_mtime_ns


def _write_text_atomic(path: Path, text: str) -> None:
    _atomic_write_text(path, text)


_ROUND_COMPARE_KEYS = ("decision", "summary", "required_changes", "reviewed_head_sha")


def _existing_round_numbers(rounds_dir: Path) -> list[int]:
    if not rounds_dir.is_dir():
        return []
    numbers: list[int] = []
    for entry in rounds_dir.iterdir():
        if entry.is_dir() and entry.name.startswith("round-"):
            suffix = entry.name[len("round-") :]
            if suffix.isdigit():
                numbers.append(int(suffix))
    return numbers


def _next_round_number(rounds_dir: Path, decision_payload: Mapping[str, Any]) -> int:
    highest = max(_existing_round_numbers(rounds_dir), default=0)
    if highest == 0:
        return 1
    prior_decision = _read_review_decision(
        rounds_dir / f"round-{highest}" / "review-decision.json"
    )
    is_retry = prior_decision is not None and all(
        prior_decision.get(key) == decision_payload.get(key) for key in _ROUND_COMPARE_KEYS
    )
    return highest if is_retry else highest + 1


def _render_round_findings(decision: dict[str, Any]) -> str:
    rendered = _render_required_changes_section(decision)
    raw_summary = decision.get("summary")
    summary_text = raw_summary.strip() if isinstance(raw_summary, str) else ""
    summary_is_usable = bool(
        summary_text
        and summary_text != LEGACY_VACUOUS_SUMMARY
        and not body_has_crash_signature(summary_text)
    )
    if rendered:
        if _EXTERNAL_FINDINGS_POINTER in rendered:
            rendered = rendered.replace(_EXTERNAL_FINDINGS_POINTER, "").rstrip("\n") + "\n"
        if summary_is_usable and _REQUIRED_CHANGES_TIER1_INTRO in rendered:
            rendered = f"{rendered.rstrip()}\n\nSummary: {defang_closing_keywords(summary_text)}\n"
        caveat = _provenance_caveat_from_decision(decision)
        if caveat:
            rendered = f"{caveat}\n\n{rendered}"
        return rendered

    raw_changes = decision.get("required_changes")
    changes = raw_changes if isinstance(raw_changes, list) else []
    safe_changes = [
        stripped
        for item in changes
        if isinstance(item, str)
        and (stripped := item.strip())
        and not body_has_crash_signature(stripped)
    ]
    parts: list[str] = []
    if safe_changes:
        parts.append("\n".join(f"- {defang_closing_keywords(item)}" for item in safe_changes))
    if summary_is_usable:
        parts.append(f"Summary: {defang_closing_keywords(summary_text)}")
    rendered = "\n\n".join(parts)
    caveat = _provenance_caveat_from_decision(decision)
    if caveat:
        rendered = f"{caveat}\n\n{rendered}" if rendered else caveat
    return rendered


def _render_rework_prompt(
    state_file: Path,
    pr: dict[str, Any],
    issue_number: int | None,
    dispatch_note: str,
    config: OrchestratorConfig,
    *,
    repo_root: Path | None = None,
) -> str:
    pr_number = int(pr["number"])
    pr_dir = state_file.parent / "prs" / f"pr-{pr_number}"
    decision = resolve_decision_payload(pr_dir)
    required_changes_section = _render_required_changes_section(decision)
    caveat = _provenance_caveat_from_decision(decision)
    if caveat:
        required_changes_section = (
            f"{caveat}\n\n{required_changes_section}" if required_changes_section else caveat
        )
    search_dirs = _rework_prompt_search_dirs(config, repo_root=repo_root)
    required_changes_section = append_required_closing_reference(
        required_changes_section, issue_number, pr
    )
    return render_prompt(
        config.dispatch.rework_template,
        {
            "pr_number": pr_number,
            "pr_title": pr.get("title", ""),
            "pr_url": pr.get("url", ""),
            "issue_number": issue_number or "UNKNOWN",
            "dispatch_note": defang_closing_keywords(dispatch_note),
            "dispatch_note_block": fenced_block(defang_closing_keywords(dispatch_note), "md"),
            "required_changes_section": required_changes_section,
            "branch_name": pr.get("headRefName", ""),
            **prompt_test_command_values(
                config.dispatch.test_command,
                repo_root,
                selection=worker_selection(
                    repo_root,
                    config.dispatch.base_ref,
                    state_file=state_file,
                    payload={"pr_number": pr.get("number"), "issue_number": issue_number},
                    probe=config.dispatch.worker_selection_probe,
                ),
            ),
        },
        search_dirs=search_dirs,
        variants=active_prompt_variants(
            [e.harness for e in config.worker.chain], repo_root, search_dirs
        ),
    )


def _write_rework_prompt(
    state_file: Path,
    pr: dict[str, Any],
    issue_number: int | None,
    dispatch_note: str,
    config: OrchestratorConfig,
    *,
    repo_root: Path | None = None,
) -> Path:
    pr_number = int(pr["number"])
    pr_dir = state_file.parent / "prs" / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = pr_dir / "rework-prompt.md"
    prompt = _render_rework_prompt(
        state_file,
        pr,
        issue_number,
        dispatch_note,
        config,
        repo_root=repo_root,
    )
    assert_rework_prompt_contracts(prompt, context=f"rework prompt for PR #{pr_number}")
    _write_text_atomic(prompt_path, prompt)
    _write_text_atomic(pr_dir / "rework-dispatch-note.txt", dispatch_note)
    return prompt_path
