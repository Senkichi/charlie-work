from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from charlie_work import review_interdiff
from charlie_work.command_result import CommandResult
from charlie_work.github import defang_closing_keywords
from charlie_work.review_decision import reclassify_human_call_verdict, record_decision
from charlie_work.unescalate_reset_fields import UNESCALATE_RELEASED_HEAD_KEY


def _workflow() -> Any:
    import charlie_work.workflow as wf

    return wf


@dataclass(frozen=True)
class VerdictWording:
    invalid_decision: str
    invalid_provenance: str
    head_noun: str
    reviewed_head_flag: str
    choose_head_hint: str


@dataclass(frozen=True)
class VerdictDifferences:
    wording: VerdictWording
    stringify_required_changes: bool
    local_decision_fields: bool


@dataclass(frozen=True)
class VerdictSubject:
    pr_number: int
    issue_number: int | None
    terminal_refusal: CommandResult | None
    escalated_refusal: CommandResult
    guard_state: Callable[[], dict[str, Any]]
    live_head: Callable[[], str | None]
    post_comment: Callable[[str], str | None]


@dataclass(frozen=True)
class DerivedVerdict:
    decision: str
    summary_text: str
    required_changes: list[str]
    findings_channel: str | None
    reclassified_human_call: tuple[str, str] | None


@dataclass(frozen=True)
class PinnedHead:
    sha: str
    source: str
    packet_head_sha: str | None
    live_head_sha: str | None


@dataclass(frozen=True)
class ReviewedContent:
    patch_id: str
    signature: Any


@dataclass(frozen=True)
class DecisionRound:
    round_number: int
    round_dir: Path
    provenance_caveat: str | None


def derive_verdict(
    decision: str,
    *,
    verdict_provenance: str,
    summary: str,
    summary_file: Path | None,
    required_changes: Sequence[Any] | None,
    human_decision_markers: Any,
    differences: VerdictDifferences,
    operator_released_head: Callable[[], bool] | None = None,
) -> DerivedVerdict | CommandResult:
    wf = _workflow()
    wording = differences.wording
    if decision not in {"approved", "request_changes", "blocked"}:
        return CommandResult(
            False,
            wording.invalid_decision.format(decision=decision),
            {"reason": "invalid_decision"},
        )
    if verdict_provenance not in wf.VERDICT_PROVENANCE_VALUES:
        return CommandResult(
            False,
            wording.invalid_provenance.format(
                provenance=verdict_provenance,
                allowed=", ".join(sorted(wf.VERDICT_PROVENANCE_VALUES)),
            ),
            {"reason": "invalid_verdict_provenance"},
        )
    summary_text = summary_file.read_text(encoding="utf-8") if summary_file else summary
    if decision in {"request_changes", "blocked"} and not summary_text.strip():
        return CommandResult(
            False,
            f"--summary or --summary-file is required for decision '{decision}'",
            {"reason": "missing_summary"},
        )

    if required_changes:
        effective = (
            [str(item) for item in required_changes]
            if (differences.stringify_required_changes)
            else list(required_changes)
        )
    else:
        effective = []
    findings_channel: str | None = None
    if decision in {"request_changes", "blocked"} and not effective:
        if wf._summary_is_vacuous(summary_text):
            findings_channel = "vacuous"
        else:
            effective = [summary_text.strip()]
            findings_channel = "derived"

    released = (
        operator_released_head is not None
        and decision == "request_changes"
        and operator_released_head()
    )
    decision, reclassified = reclassify_human_call_verdict(
        decision,
        effective,
        markers=human_decision_markers,
        verdict_provenance=verdict_provenance,
        operator_released_head=released,
    )
    return DerivedVerdict(decision, summary_text, effective, findings_channel, reclassified)


def check_recordable(subject: VerdictSubject) -> CommandResult | None:
    if subject.terminal_refusal is not None:
        return subject.terminal_refusal
    state = subject.guard_state()
    pr_state = (state.get("prs") or {}).get(str(subject.pr_number), {})
    issue_state = (
        (state.get("issues") or {}).get(str(subject.issue_number), {})
        if subject.issue_number is not None
        else {}
    )
    if pr_state.get("status") == "escalated" or issue_state.get("status") == "escalated":
        return subject.escalated_refusal
    return None


def pin_reviewed_head(
    subject: VerdictSubject,
    *,
    packet_head_sha: str | None,
    reviewed_head: str | None,
    allow_stale_head: bool,
    differences: VerdictDifferences,
) -> PinnedHead | CommandResult:
    wording = differences.wording
    live_head_sha = subject.live_head()
    if reviewed_head is not None:
        if packet_head_sha is not None and reviewed_head == packet_head_sha:
            if (
                not allow_stale_head
                and live_head_sha is not None
                and packet_head_sha != live_head_sha
            ):
                return CommandResult(
                    False,
                    f"reviewed head ({reviewed_head}) matches packet head "
                    f"({packet_head_sha}) but live {wording.head_noun} head has moved to "
                    f"({live_head_sha}); verdict not recorded — head moved "
                    "during build, will re-review next pass",
                    {
                        "pr": subject.pr_number,
                        "issue": subject.issue_number,
                        "reason": "head_moved_during_build",
                        "packet_head_sha": packet_head_sha,
                        "live_head_sha": live_head_sha,
                    },
                )
            return PinnedHead(reviewed_head, "packet", packet_head_sha, live_head_sha)
        if live_head_sha is not None and reviewed_head == live_head_sha:
            return PinnedHead(reviewed_head, "live", packet_head_sha, live_head_sha)
        options: list[str] = []
        if packet_head_sha is not None:
            options.append(f"packet head {packet_head_sha}")
        if live_head_sha is not None:
            options.append(f"live head {live_head_sha}")
        options_str = " or ".join(options) if options else "any available head"
        return CommandResult(
            False,
            f"{wording.reviewed_head_flag} {reviewed_head} does not match {options_str}",
            {"reason": "reviewed_head_mismatch"},
        )
    if (
        packet_head_sha is not None
        and live_head_sha is not None
        and (packet_head_sha != live_head_sha)
    ):
        return CommandResult(
            False,
            f"review packet head ({packet_head_sha}) differs from live "
            f"{wording.head_noun} head ({live_head_sha}); "
            f"{wording.choose_head_hint} the head the verdict applies to",
            {"reason": "head_moved_during_build"},
        )
    if packet_head_sha is not None:
        return PinnedHead(packet_head_sha, "packet", packet_head_sha, live_head_sha)
    if live_head_sha is not None:
        return PinnedHead(live_head_sha, "live", packet_head_sha, live_head_sha)
    return CommandResult(
        False,
        f"no packet or live {wording.head_noun} head available",
        {"reason": "no_head_available"},
    )


def reviewed_content(diff: str | None) -> ReviewedContent:
    wf = _workflow()
    if not diff:
        return ReviewedContent("", wf.DiffContentSignature((), frozenset()))
    return ReviewedContent(wf._calculate_patch_id(diff), wf._diff_content_signature(diff))


def write_decision_round(
    pr_dir: Path,
    subject: VerdictSubject,
    *,
    decision: str,
    summary_text: str,
    required_changes: list[str],
    findings_channel: str | None,
    reclassified_human_call: tuple[str, str] | None,
    verdict_provenance: str,
    verdict_source: str | None,
    pinned: PinnedHead,
    content: ReviewedContent,
    body_sha256: str | None,
    external_findings: list[str] | None,
    ingestion_before: str | None,
    escalated: bool,
    reviewed_at: str,
    next_round_number: Callable[[Path, dict[str, Any]], int],
    differences: VerdictDifferences,
) -> DecisionRound:
    wf = _workflow()
    decision_payload: dict[str, Any] = {
        "pr_number": subject.pr_number,
        "issue_number": subject.issue_number,
        "decision": decision,
        "summary": summary_text,
        "required_changes": required_changes,
        "verdict_provenance": verdict_provenance,
        "reviewed_head_sha": pinned.sha,
        "reviewed_head_source": pinned.source,
        "reviewed_patch_id": content.patch_id,
        "reviewed_changed_lines": list(content.signature.changed_lines),
        "reviewed_changed_files": sorted(content.signature.changed_files),
        "reviewed_has_binary": content.signature.has_binary,
        "carried_forward_from": [],
        "reviewed_at": reviewed_at,
    }
    if differences.local_decision_fields:
        decision_payload["local"] = True
    if body_sha256 is not None:
        decision_payload["reviewed_body_sha256"] = body_sha256
    if findings_channel is not None:
        decision_payload["findings_channel"] = findings_channel
    if external_findings is not None:
        decision_payload["external_findings"] = external_findings
    if ingestion_before is not None:
        decision_payload["before"] = ingestion_before
    if verdict_source is not None:
        decision_payload["verdict_source"] = verdict_source
    provenance_caveat: str | None = None
    if decision in {"request_changes", "blocked"}:
        provenance_caveat = wf.provenance_caveat_for(verdict_source)
        if provenance_caveat is not None:
            decision_payload["provenance_caveat"] = provenance_caveat
    if differences.local_decision_fields and reclassified_human_call is not None:
        matched_item, matched_marker = reclassified_human_call
        decision_payload["human_call_reclassified_from"] = "request_changes"
        decision_payload["human_call_marker"] = {"item": matched_item, "marker": matched_marker}
    decision_payload["escalated"] = escalated

    decision_path = pr_dir / "review-decision.json"
    if decision_path.exists():
        try:
            with decision_path.open("r", encoding="utf-8") as handle:
                existing = json.load(handle)
            if isinstance(existing, dict) and isinstance(
                existing.get("authorized_override"), dict
            ):
                decision_payload["authorized_override"] = existing["authorized_override"]
        except (OSError, json.JSONDecodeError):
            pass
    rounds_dir = pr_dir / "rounds"
    round_number = next_round_number(rounds_dir, decision_payload)
    round_dir = rounds_dir / f"round-{round_number}"
    record_decision(pr_dir, decision_payload, None)
    review_interdiff.archive_round_diff(pr_dir, round_dir)
    return DecisionRound(round_number, round_dir, provenance_caveat)


def post_verdict_comment(
    subject: VerdictSubject,
    *,
    round_number: int,
    decision: str,
    summary_text: str,
    provenance_caveat: str | None,
    required_changes: list[str],
    findings_channel: str | None,
) -> str | None:
    body_parts = [f"## Fleet review - round {round_number} - {decision}"]
    if summary_text:
        body_parts.append(defang_closing_keywords(summary_text))
    if provenance_caveat is not None:
        body_parts.append(provenance_caveat)
    if required_changes and findings_channel != "derived":
        body_parts.append(
            "### Required changes\n"
            + "\n".join(f"- {defang_closing_keywords(str(rc))}" for rc in required_changes)
        )
    return subject.post_comment("\n\n".join(body_parts))


def with_comment_error(label_error: dict[str, Any] | None, error: str) -> dict[str, Any]:
    if label_error is None:
        return {"comment_error": error}
    label_error["comment_error"] = error
    return label_error


def record_branch_name(record: Mapping[str, Any]) -> str:
    return str(record.get("branch") or record.get("headRefName") or "")


def _read_state(state_file: Path) -> Mapping[str, Any]:
    from charlie_work.state_snapshot import read_state_snapshot

    return read_state_snapshot(state_file) or {}


def operator_release_lookup(
    state_file: Path,
    pr_number: int,
    resolve_head: Callable[[Mapping[str, Any]], str | None],
) -> Callable[[], bool]:
    def _released() -> bool:
        pr_record = (_read_state(state_file).get("prs") or {}).get(str(pr_number))
        if not isinstance(pr_record, Mapping):
            return False
        stamped = pr_record.get(UNESCALATE_RELEASED_HEAD_KEY)
        return bool(stamped) and stamped == resolve_head(pr_record)

    return _released
