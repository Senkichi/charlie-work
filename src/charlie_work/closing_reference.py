from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Protocol

from .issue_linking import _CLOSING_KEYWORDS_ALT

_CLOSING_LINE_RE = re.compile(
    r"^[ \t]*" + _CLOSING_KEYWORDS_ALT + r"[ \t]+(?:([\w.-]+/[\w.-]+))?#(\d+)[ \t]*$",
    flags=re.IGNORECASE | re.MULTILINE,
)


@dataclass(frozen=True)
class ClosingLineMatch:
    line: str
    repo: str | None
    issue_number: int
    start: int
    end: int


@dataclass(frozen=True)
class ValidationResult:
    body: str
    changed: bool
    findings: tuple[str, ...]
    target_issue_open: bool | None


class _IssueViewer(Protocol):
    def issue_view(self, number: int) -> dict[str, Any]: ...


def validate_closing_reference(
    body: str,
    issue_number: int,
    repo: str,
    gh: _IssueViewer | None = None,
) -> ValidationResult:
    matches = [
        ClosingLineMatch(
            line=m.group(0),
            repo=m.group(1),
            issue_number=int(m.group(2)),
            start=m.start(),
            end=m.end(),
        )
        for m in _CLOSING_LINE_RE.finditer(body)
    ]

    findings: list[str] = []
    new_body = body

    if not matches:
        canonical = f"Closes #{issue_number}"
        new_body = f"{canonical}\n\n{body}" if body.strip() else canonical
        findings.append("missing closing line added")
    elif len(matches) == 1:
        match = matches[0]
        is_correct = match.issue_number == issue_number and (
            match.repo is None or match.repo == repo
        )
        if is_correct:
            findings.clear()
        else:
            qualifier = f"{repo}#" if match.repo else "#"
            canonical_line = f"Closes {qualifier}{issue_number}"
            new_body = body[: match.start] + canonical_line + body[match.end :]
            findings.append("closing reference rewritten")
    else:
        canonical = f"Closes #{issue_number}"
        pieces: list[str] = []
        cursor = 0
        for index, match in enumerate(matches):
            pieces.append(body[cursor : match.start])
            pieces.append(canonical if index == 0 else "")
            cursor = match.end
        pieces.append(body[cursor:])
        new_body = "".join(pieces)
        findings.append("multiple closing lines collapsed to one")

    target_issue_open: bool | None = None
    if gh is not None:
        try:
            issue = gh.issue_view(issue_number)
        except Exception:
            issue = None
        if isinstance(issue, dict) and issue:
            state = str(issue.get("state") or "").upper()
            if state in ("OPEN", "CLOSED"):
                target_issue_open = state == "OPEN"

    return ValidationResult(
        body=new_body,
        changed=new_body != body,
        findings=tuple(findings),
        target_issue_open=target_issue_open,
    )


def closing_issues_referenced_numbers(pr_view: dict[str, Any]) -> set[int]:
    refs = pr_view.get("closingIssuesReferences")
    if not isinstance(refs, list):
        return set()
    numbers: set[int] = set()
    for ref in refs:
        if isinstance(ref, dict) and isinstance(ref.get("number"), int):
            numbers.add(ref["number"])
    return numbers


CLOSING_LINK_RECHECK_DELAYS_SECONDS: tuple[float, ...] = (3.0, 10.0)


def _default_sleep(seconds: float) -> None:
    time.sleep(seconds)


def probe_closing_link(
    gh: Any,
    pr_number: int,
    issue_number: int,
    *,
    fields: str,
) -> set[int] | None:
    attempts = len(CLOSING_LINK_RECHECK_DELAYS_SECONDS) + 1
    linked: set[int] | None = None
    for attempt in range(attempts):
        if attempt:
            _default_sleep(CLOSING_LINK_RECHECK_DELAYS_SECONDS[attempt - 1])
        try:
            linked = closing_issues_referenced_numbers(gh.pr_view(pr_number, fields=fields))
        except Exception:
            linked = None
            continue
        if issue_number in linked:
            return linked
    return linked
