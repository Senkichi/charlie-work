from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .opencode_log import OpencodeProgress

from . import markdown_fence, markdown_guard, verdict_parsing
from .claude_code import extract_event_text, iter_stream_json_events
from .config import OrchestratorConfig
from .throttle_signatures import match_quota_tail, match_throttle_tail

_LINE_START_JSON_OPENER_RE = re.compile(r"^```json[ \t]*$")


def extract_trailing_fenced_verdict(text: str) -> dict[str, Any] | None:
    lines = text.rstrip().splitlines()
    if not lines or lines[-1].rstrip() != "```":
        return None
    for index in range(len(lines) - 2, -1, -1):
        line = lines[index]
        if not line.startswith("```"):
            continue
        if not _LINE_START_JSON_OPENER_RE.match(line):
            return None
        try:
            data = json.loads("\n".join(lines[index + 1 : -1]).strip())
        except json.JSONDecodeError:
            return None
        return verdict_parsing._validate_review_verdict(data)
    return None


def extract_verdict_from_plaintext_log(log_text: str) -> dict[str, Any] | None:
    raw_events: list[markdown_guard.Disagreement] = []
    verdict = verdict_parsing._extract_verdict_from_text(
        log_text, on_disagreement=raw_events.append
    )
    normalized = markdown_fence.restore_message_boundaries(log_text)
    if verdict is None:
        return verdict_parsing._extract_verdict_from_text(normalized)
    if raw_events and normalized != log_text:
        normalized_events: list[markdown_guard.Disagreement] = []
        confirmed = verdict_parsing._extract_verdict_from_text(
            normalized, on_disagreement=normalized_events.append
        )
        if (
            confirmed is not None
            and confirmed["decision"] == verdict["decision"]
            and not normalized_events
        ):
            return verdict
    for event in raw_events:
        markdown_guard.emit_disagreement(event)
    return verdict


def extract_verdict_from_log_text(log_text: str) -> dict[str, Any] | None:
    verdict = extract_trailing_fenced_verdict(log_text)
    if verdict is not None:
        return verdict
    verdict = extract_verdict_from_plaintext_log(log_text)
    if verdict is not None:
        return verdict
    verdict = verdict_parsing._extract_verdict_from_stream_json(log_text)
    if verdict is not None:
        return verdict
    from .opencode_log import last_text_event

    final_text = last_text_event(log_text)
    return verdict_parsing._extract_verdict_from_text(final_text) if final_text else None


def recover_review_log_texts(log_text: str) -> tuple[list[str], "OpencodeProgress | None"]:
    texts: list[str] = []
    for event in iter_stream_json_events(log_text):
        text = extract_event_text(event)
        if text.strip():
            texts.append(text.strip())
    if texts:
        return texts, None
    from .opencode_log import session_progress

    oc = session_progress(log_text)
    if oc is not None:
        texts.extend(oc.texts)
    return texts, oc


_REVIEW_THROTTLE_TAIL_CHARS = 2048


def _default_review_throttle_error_markers() -> tuple[str, ...]:
    return tuple(OrchestratorConfig().runtime.throttle_error_markers)


def _default_review_quota_error_markers() -> tuple[str, ...]:
    return tuple(OrchestratorConfig().runtime.quota_error_markers)


def _log_died_on_provider_error(
    log_path: Path,
    throttle_markers: Sequence[str],
    quota_markers: Sequence[str],
) -> bool:
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if not log_text:
        return False
    from .opencode_log import provider_error_digest

    digest = provider_error_digest(log_text)
    if not digest:
        return False
    tail = (
        digest[-_REVIEW_THROTTLE_TAIL_CHARS:]
        if len(digest) > _REVIEW_THROTTLE_TAIL_CHARS
        else digest
    )
    return match_throttle_tail(tail, throttle_markers)[0] or match_quota_tail(tail, quota_markers)


def _log_tail_throttled(log_path: Path, markers: Sequence[str]) -> bool:
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if not log_text:
        return False
    if len(log_text) > _REVIEW_THROTTLE_TAIL_CHARS:
        tail = log_text[-_REVIEW_THROTTLE_TAIL_CHARS:]
    else:
        tail = log_text
    return match_throttle_tail(tail, markers)[0]
