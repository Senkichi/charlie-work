from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence

from . import markdown_fence, markdown_guard, verdict_log_extraction
from .claude_code import extract_event_text, iter_stream_json_events, parse_claude_events
from .config import OrchestratorConfig
from .review_harness_auth import harness_auth_evidence_from_files

CAUSE_UNKNOWN: dict[str, Any] = {"cause": "unknown"}

_VERDICT_FENCE_RE = re.compile(r"```(?:[a-zA-Z0-9_+-]*)\s*\n(.*?)```", re.DOTALL)

_REVIEW_MD_PATH_RE = re.compile(r"(?:[A-Za-z]:[\\/]|~[\\/]|/)[^\s`\"'<>|*?:]+\.md")

_REVIEW_FALLBACK_FILE_MAX_BYTES = 1024 * 1024
_REVIEW_FALLBACK_MTIME_SLACK_S = 120
_REVIEW_FALLBACK_MAX_CANDIDATES = 8


def _validate_review_verdict(data: Any) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None

    decision = data.get("decision")
    if decision not in {"approved", "request_changes", "blocked"}:
        return None

    summary = data.get("summary")
    if not isinstance(summary, str):
        return None
    stripped_summary = summary.strip()
    if not stripped_summary:
        return None
    if stripped_summary.startswith("<") and stripped_summary.endswith(">"):
        return None

    required_changes = data.get("required_changes")
    if required_changes is not None and not isinstance(required_changes, list):
        return None
    if required_changes is not None and not all(
        isinstance(item, str) for item in required_changes
    ):
        return None

    return {
        "decision": decision,
        "summary": summary,
        "required_changes": required_changes if required_changes is not None else [],
    }


def _legacy_extract_verdict_from_text(text: str) -> dict[str, Any] | None:
    for match in reversed(list(_VERDICT_FENCE_RE.finditer(text))):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        verdict = _validate_review_verdict(data)
        if verdict is not None:
            return verdict
    return None


def _scan_extract_verdict_from_text(text: str) -> dict[str, Any] | None:
    for body in markdown_fence.fence_bodies_latest_first(text):
        candidate = body.strip()
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        verdict = _validate_review_verdict(data)
        if verdict is not None:
            return verdict
    return None


def _extract_verdict_from_text(
    text: str, *, on_disagreement: markdown_guard.DisagreementCallback | None = None
) -> dict[str, Any] | None:
    return markdown_guard.choose_more_severe(
        _legacy_extract_verdict_from_text(text),
        _scan_extract_verdict_from_text(text),
        guard=markdown_guard.GUARD_VERDICT,
        decision_of=lambda verdict: verdict["decision"],
        on_disagreement=on_disagreement,
    )


def _strip_fenced_blocks(text: str) -> str:
    return markdown_fence.strip_fenced_blocks(text)


def _extract_verdict_from_stream_json(raw_text: str) -> dict[str, Any] | None:
    result_text: str | None = None
    last_assistant_text: str | None = None
    for event in iter_stream_json_events(raw_text):
        text = extract_event_text(event)
        if not text:
            continue
        if event.get("type") == "result":
            result_text = text
        else:
            last_assistant_text = text

    for text in (result_text, last_assistant_text):
        if text:
            verdict = _extract_verdict_from_text(text)
            if verdict is not None:
                return verdict
    return None


def _parse_review_verdict_from_log(log_path: Path) -> dict[str, Any] | None:
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    return verdict_log_extraction.extract_verdict_from_log_text(log_text)


def _session_mtime_cutoff(started_at: str | None) -> datetime | None:
    if not started_at:
        return None
    try:
        cutoff = datetime.fromisoformat(started_at.replace("Z", "+00:00")) - timedelta(
            seconds=_REVIEW_FALLBACK_MTIME_SLACK_S
        )
    except ValueError:
        return None
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=UTC)
    return cutoff


def _parse_review_verdict_from_events(
    events_path: Path, *, started_at: str | None
) -> dict[str, Any] | None:
    cutoff = _session_mtime_cutoff(started_at)
    if cutoff is None:
        return None
    try:
        if datetime.fromtimestamp(events_path.stat().st_mtime, tz=UTC) < cutoff:
            return None
        raw_text = events_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _extract_verdict_from_stream_json(raw_text)


def _parse_review_verdict_from_files(
    log_path: Path,
    packet_dir: Path,
    started_at: str | None,
) -> tuple[dict[str, Any], str] | None:
    cutoff = _session_mtime_cutoff(started_at)
    if cutoff is None:
        return None

    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        log_text = ""

    candidates: list[Path] = []
    seen: set[str] = set()

    texts = [
        text
        for text in (extract_event_text(event) for event in iter_stream_json_events(log_text))
        if text
    ]
    if not texts and log_text:
        texts = [log_text]
    for text in reversed(texts):
        for match in _REVIEW_MD_PATH_RE.finditer(text):
            raw = match.group(0)
            if raw not in seen:
                seen.add(raw)
                candidates.append(Path(raw).expanduser())

    try:
        excluded_root = packet_dir.resolve()
    except OSError:
        excluded_root = packet_dir

    def _inside_packet_dir(candidate: Path) -> bool:
        try:
            resolved = candidate.resolve()
        except OSError:
            return False
        return resolved == excluded_root or excluded_root in resolved.parents

    readable: list[Path] = []
    for candidate in candidates:
        if _inside_packet_dir(candidate):
            continue
        try:
            stat = candidate.stat()
        except OSError:
            continue
        if not candidate.is_file():
            continue
        if stat.st_size > _REVIEW_FALLBACK_FILE_MAX_BYTES:
            continue
        if datetime.fromtimestamp(stat.st_mtime, tz=UTC) < cutoff:
            continue
        readable.append(candidate)
        if len(readable) >= _REVIEW_FALLBACK_MAX_CANDIDATES:
            break

    for candidate in readable:
        try:
            content = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        verdict = _extract_verdict_from_text(content)
        if verdict is not None:
            return verdict, str(candidate)

    return None


def _reviewer_session_metrics(events_path: Path, verdict_source: str) -> dict[str, Any] | None:
    progress = parse_claude_events(events_path)
    if progress is None:
        return None
    return {
        "tokens": progress.tokens,
        "cost_usd": progress.cost_usd,
        "turn_count": progress.turn_count,
        "tool_call_count": progress.tool_call_count,
        "verdict_source": verdict_source,
    }


REVIEW_MISS_TURN_LIMIT = "turn_limit_summary_posted"
REVIEW_MISS_LAUNCH_FAILED = "launch_failed"
REVIEW_MISS_DIED_MID_SESSION = "died_mid_session"

_DEFAULT_REVIEW_SESSION_LIMIT_MARKERS = OrchestratorConfig().runtime.session_limit_markers


@dataclass(frozen=True)
class ReviewSessionOutcome:
    text: str
    reason: str
    turn_count: int
    tool_call_count: int
    terminating_cause: dict[str, Any] = field(default_factory=lambda: dict(CAUSE_UNKNOWN))
    harness_auth_evidence: str | None = None

    @property
    def did_substantial_work(self) -> bool:
        return self.reason != REVIEW_MISS_LAUNCH_FAILED


REVIEW_SESSION_FAILED_HEADING = "## Reviewer session failed to start"
REVIEW_SESSION_SUMMARY_HEADING = "## Reviewer session summary (no verdict produced)"


def body_has_crash_signature(text: str) -> bool:
    stripped = text.lstrip()
    return stripped.startswith(REVIEW_SESSION_FAILED_HEADING) or stripped.startswith(
        REVIEW_SESSION_SUMMARY_HEADING
    )


EXEC_REJECTED_LOG_SIGNATURE = "rejected a tool call that requires confirmation"
CAUSE_REVIEWER_EXEC_REJECTED = "reviewer_exec_rejected"


def _log_reports_exec_rejection(log_path: Path) -> bool:
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return EXEC_REJECTED_LOG_SIGNATURE in text.lower()


_RESULT_EVENT_CAUSE_FIELDS: tuple[str, ...] = (
    "is_error",
    "subtype",
    "api_error_status",
    "terminal_reason",
    "stop_reason",
)


def _extract_terminating_cause(
    events_path: Path,
    log_path: Path,
    *,
    exit_code: int | None = None,
) -> dict[str, Any]:
    cause: dict[str, Any] = {}

    result_event: dict[str, Any] | None = None
    last_event_type: str | None = None
    scanned = False
    for source_path in (events_path, log_path):
        if result_event is not None:
            break
        if not source_path.exists():
            continue
        try:
            raw_text = source_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        scanned = True
        for event in iter_stream_json_events(raw_text):
            if not isinstance(event, dict):
                continue
            etype = event.get("type")
            if etype is not None:
                last_event_type = str(etype)
            if etype == "result":
                result_event = event

    if result_event is not None:
        cause["result_event"] = "present"
        for field_name in _RESULT_EVENT_CAUSE_FIELDS:
            if field_name in result_event:
                cause[field_name] = result_event[field_name]
    elif scanned:
        cause["result_event"] = "absent"
        if last_event_type is not None:
            cause["last_event_type"] = last_event_type

    if exit_code is not None:
        cause["exit_code"] = exit_code

    if not cause:
        return dict(CAUSE_UNKNOWN)

    if "cause" not in cause:
        if result_event is None and _log_reports_exec_rejection(log_path):
            cause["cause"] = CAUSE_REVIEWER_EXEC_REJECTED
        elif result_event is not None:
            terminal_reason = result_event.get("terminal_reason")
            subtype = result_event.get("subtype")
            is_error = result_event.get("is_error")
            if is_error:
                detail = terminal_reason if subtype == "success" else subtype or terminal_reason
                cause["cause"] = f"result_error:{detail or 'unknown'}"
            else:
                cause["cause"] = f"result_ok:{terminal_reason or subtype or 'completed'}"
        elif exit_code is not None:
            cause["cause"] = f"exit_code:{exit_code}"
        else:
            cause["cause"] = "stream_cut_no_result_event"

    return cause


def _extract_review_session_summary(
    events_path: Path,
    log_path: Path,
    max_turns: int,
    *,
    session_limit_markers: Sequence[str] | None = None,
    throttle_error_markers: Sequence[str] | None = None,
    quota_error_markers: Sequence[str] | None = None,
    exit_code: int | None = None,
    harness_auth_evidence: Callable[[str], str | None] | None = None,
) -> ReviewSessionOutcome | None:
    progress = parse_claude_events(events_path)
    assistant_texts: list[str] = []

    if events_path.exists():
        try:
            raw_events = events_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raw_events = ""
        for event in iter_stream_json_events(raw_events):
            text = extract_event_text(event)
            if text.strip():
                assistant_texts.append(text.strip())

    oc_progress = None
    if not assistant_texts:
        try:
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_text = ""
        recovered, oc_progress = verdict_log_extraction.recover_review_log_texts(log_text)
        assistant_texts.extend(recovered)
        if not assistant_texts and oc_progress is not None:
            assistant_texts.append("(the session produced no assistant text before it ended)")
        if not assistant_texts:
            stripped = _strip_fenced_blocks(log_text)
            for line in stripped.splitlines():
                stripped_line = line.strip()
                if stripped_line and not stripped_line.startswith((">", "#", "-")):
                    assistant_texts.append(stripped_line)

    if not assistant_texts:
        return None

    metrics = progress or oc_progress
    turn_count = metrics.turn_count if metrics else 0
    tool_call_count = metrics.tool_call_count if metrics else 0
    tokens = progress.tokens if progress else None
    cost_usd = progress.cost_usd if progress else None

    harness_evidence = harness_auth_evidence_from_files(
        events_path, log_path, harness_auth_evidence
    )

    markers = (
        session_limit_markers
        if session_limit_markers is not None
        else _DEFAULT_REVIEW_SESSION_LIMIT_MARKERS
    )

    throttle_markers = (
        throttle_error_markers
        if throttle_error_markers is not None
        else verdict_log_extraction._default_review_throttle_error_markers()
    )
    quota_markers = (
        quota_error_markers
        if quota_error_markers is not None
        else verdict_log_extraction._default_review_quota_error_markers()
    )

    if turn_count == 0 and tool_call_count == 0:
        reason = REVIEW_MISS_LAUNCH_FAILED
    elif harness_evidence is not None:
        reason = REVIEW_MISS_LAUNCH_FAILED
    elif (
        tool_call_count == 0
        and oc_progress is not None
        and verdict_log_extraction._log_died_on_provider_error(
            log_path, throttle_markers, quota_markers
        )
    ):
        reason = REVIEW_MISS_LAUNCH_FAILED
    elif max_turns > 0 and turn_count >= max_turns:
        reason = REVIEW_MISS_TURN_LIMIT
    elif tool_call_count == 0 and verdict_log_extraction._log_tail_throttled(log_path, markers):
        reason = REVIEW_MISS_LAUNCH_FAILED
    else:
        reason = REVIEW_MISS_DIED_MID_SESSION

    exec_rejected = _log_reports_exec_rejection(log_path)

    if exec_rejected:
        parts = [f"{REVIEW_SESSION_SUMMARY_HEADING}\n"]
        parts.append(
            "The automated reviewer started and ran, then its session was ended "
            "when it attempted a shell command that headless mode does not "
            "auto-approve (the command was rejected and the session stopped). "
            "No verdict was produced. This is a reviewer permission-policy "
            "failure, not a judgement about this PR.\n"
        )
        parts.append("\n### Reviewer process output:\n")
    elif reason == REVIEW_MISS_LAUNCH_FAILED:
        parts = [f"{REVIEW_SESSION_FAILED_HEADING}\n"]
        parts.append(
            "The automated reviewer exited before running a single turn, so no "
            "review was performed. This is an environmental or launch failure, "
            "not a judgement about this PR.\n"
        )
        parts.append("\n### Error output from the reviewer process:\n")
    else:
        parts = [f"{REVIEW_SESSION_SUMMARY_HEADING}\n"]
        if reason == REVIEW_MISS_TURN_LIMIT:
            parts.append(
                f"The automated reviewer hit the {max_turns}-turn limit before "
                f"producing a structured verdict.\n"
            )
        else:
            parts.append(
                f"The automated reviewer ran for {turn_count} turns "
                f"({tool_call_count} tool calls) but did not produce a structured verdict.\n"
            )
        parts.append("\n### Recent analysis from the reviewer:\n")

    recent = assistant_texts[-3:]
    for text in recent:
        if len(text) > 2000:
            text = text[:2000] + "\n... (truncated)"
        parts.append(text)
        parts.append("\n---\n")

    meta_parts: list[str] = []
    if turn_count:
        meta_parts.append(f"turns: {turn_count}")
    if tool_call_count:
        meta_parts.append(f"tool calls: {tool_call_count}")
    if tokens is not None:
        meta_parts.append(f"tokens: {tokens:,}")
    if cost_usd is not None:
        meta_parts.append(f"cost: ${cost_usd:.4f}")
    if meta_parts:
        parts.append(f"\n*{' · '.join(meta_parts)}*")

    return ReviewSessionOutcome(
        text="\n".join(parts),
        reason=reason,
        turn_count=turn_count,
        tool_call_count=tool_call_count,
        terminating_cause=_extract_terminating_cause(events_path, log_path, exit_code=exit_code),
        harness_auth_evidence=harness_evidence,
    )


_EXTRACTED_VERDICT_SOURCES: frozenset[str] = frozenset({"log", "events"})


def is_extracted_verdict_source(verdict_source: str | None) -> bool:
    if verdict_source is None:
        return False
    if verdict_source in _EXTRACTED_VERDICT_SOURCES:
        return True
    return verdict_source.startswith("file:")


def provenance_caveat_for(verdict_source: str | None) -> str | None:
    if not is_extracted_verdict_source(verdict_source):
        return None
    return (
        "**Provenance caveat (issue #1485):** This verdict was "
        "reconstructed from a partial reviewer session log "
        f"(verdict_source: {verdict_source}) and may be incomplete or "
        'incorrect. Re-verify any factual claims (e.g. "already merged", '
        '"duplicate", "byte-identical") before acting on them, '
        "especially before taking destructive-adjacent actions like "
        "closing a PR."
    )
