from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any


def exempt_reason_for_pr(body: str, commit_messages: Sequence[str], marker: str) -> str:
    exempt_re = re.compile(rf"^{re.escape(marker)}\s*(?P<reason>.+)$", re.M)
    match = exempt_re.search(body)
    if match:
        reason = match.group("reason").strip()
        if reason:
            return reason
    return exempt_reason_from_commit_trailers(commit_messages, marker)


def exempt_reason_from_commit_trailers(messages: Sequence[str], marker: str) -> str:
    trailer_re = re.compile(rf"^{re.escape(marker)}\s*(?P<reason>.+)$")
    for message in messages:
        paragraphs = re.split(r"\n\s*\n", message.replace("\r\n", "\n").strip())
        if len(paragraphs) < 2:
            continue
        for line in paragraphs[-1].splitlines():
            match = trailer_re.match(line.strip())
            if match and match.group("reason").strip():
                return match.group("reason").strip()
    return ""


def newly_claimed_exempt_reason(
    body: str,
    commits: Sequence[Mapping[str, Any]],
    reviewed_head_sha: str,
    marker: str,
) -> str:
    if not marker or not reviewed_head_sha:
        return ""
    messages_now: list[str] = []
    messages_then: list[str] = []
    head_seen = False
    for entry in commits:
        if not isinstance(entry, Mapping):
            continue
        commit = entry.get("commit")
        message = commit.get("message") if isinstance(commit, Mapping) else None
        text = str(message or "")
        messages_now.append(text)
        if not head_seen:
            messages_then.append(text)
            if str(entry.get("sha") or "") == reviewed_head_sha:
                head_seen = True
    if not head_seen:
        return ""
    reason_now = exempt_reason_for_pr(body, messages_now, marker)
    if not reason_now:
        return ""
    if exempt_reason_for_pr(body, messages_then, marker):
        return ""
    return reason_now
