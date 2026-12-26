from __future__ import annotations

import logging
from typing import Any

import charlie_work.workflow as _wf
from charlie_work.citation_check import (
    CitationVerdict,
    drift_fingerprint as citation_drift_fingerprint,
    drifted_verdicts as drifted_citation_verdicts,
    format_verdict_status_cell,
    verify_citations,
)
from charlie_work.subprocess_runner import run_captured


def _check_issue_citations(
    self,
    issue_number: int,
    full_issue: dict[str, Any],
    previous_entries: dict[int, dict[str, Any]],
) -> dict[int, tuple[str, list[CitationVerdict]]]:
    body = str(full_issue.get("body") or "")
    if not body.strip():
        return {}
    try:
        verdicts = verify_citations(body, self.repo_root)
    except Exception:
        logging.getLogger(__name__).warning(
            "citation_check failed issue=%d", issue_number, exc_info=True
        )
        return {}
    drifted = drifted_citation_verdicts(verdicts)
    new_fp = citation_drift_fingerprint(verdicts)
    prev_entry = previous_entries.get(issue_number, {})
    prev_fp = prev_entry.get("citation_drift_fingerprint")
    if (prev_fp or "") == new_fp:
        return {}
    if new_fp:
        self._post_citation_drift_comment(issue_number, drifted)
    return {issue_number: (new_fp, drifted)}


def _post_citation_drift_comment(self, issue_number: int, drifted: list[CitationVerdict]) -> None:
    head_sha = self._read_head_sha_best_effort()
    lines = [
        f"{_wf.ORCHESTRATOR_COMMENT_MARKER}",
        "",
        "## Citation drift detected (issue #1000)",
        "",
        "One or more ``path:line`` citations in this issue no longer match the"
        " working tree. A worker reading the bare line number would land on"
        " unrelated code and may infer the defect was already fixed. **Grep for"
        " the cited symbol or surrounding context instead of trusting the line"
        " number**, and consider re-filing with a symbol citation (see"
        ' ``CONTRIBUTING.md`` -- "Citing code in issues").',
        "",
    ]
    if head_sha:
        lines.append(f"Verified against `HEAD` = `{head_sha}`.")
        lines.append("")
    lines.append("| citation | status |")
    lines.append("|---|---|")
    for v in drifted:
        lines.append(f"| `{v.citation.raw}` | {format_verdict_status_cell(v)} |")
    body = "\n".join(lines)
    issue_dir = self.paths.issues / f"issue-{issue_number}"
    try:
        issue_dir.mkdir(parents=True, exist_ok=True)
        body_path = issue_dir / "citation-drift-comment.md"
        body_path.write_text(body, encoding="utf-8")
        self.gh.issue_comment(issue_number, body_path)
    except Exception:
        logging.getLogger(__name__).warning(
            "citation drift comment post failed issue=%d", issue_number, exc_info=True
        )


def _read_head_sha_best_effort(self) -> str | None:
    try:
        res = run_captured(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo_root,
            timeout_seconds=15,
        )
        if not res.ok:
            return None
        return res.stdout.strip() or None
    except Exception:
        return None
