from __future__ import annotations

import json
from datetime import datetime

import charlie_work.workflow as _wf
from charlie_work.attachment_contracts import hook_entry as attachment_hook_entry
from charlie_work.attachment_contracts.model import AdvisoryRecord
from charlie_work.command_result import CommandResult
from charlie_work.iso_timestamp import parse_iso_timestamp
from charlie_work.workflow_delegation import as_staticmethod


def _read_advisories_from_pr_comment(self, pr_number: int) -> tuple[AdvisoryRecord, ...] | None:
    owner_repo = "{owner}/{repo}"
    comments = _wf._gh_api_list(self.gh, f"repos/{owner_repo}/issues/{pr_number}/comments")
    marker_body: str | None = None
    for item in comments:
        body = item.get("body")
        if isinstance(body, str) and body.lstrip().startswith(
            attachment_hook_entry.ADVISORY_COMMENT_MARKER
        ):
            marker_body = body
    if marker_body is None:
        return None
    parsed = attachment_hook_entry.parse_advisories_comment(marker_body)
    return parsed if parsed is not None else ()


def _read_packet_head_oid(self, pr_number: int) -> str | None:
    pr_json_path = self.paths.prs / f"pr-{pr_number}" / "pr.json"
    if not pr_json_path.exists():
        return None
    try:
        with pr_json_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("headRefOid")
    return str(value) if value is not None else None


def _read_packet_body(self, pr_number: int) -> str | None:
    pr_json_path = self.paths.prs / f"pr-{pr_number}" / "pr.json"
    if not pr_json_path.exists():
        return None
    try:
        with pr_json_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("body")
    return value if isinstance(value, str) else None


def _read_packet_built_at(self, pr_number: int) -> datetime | None:
    pr_json_path = self.paths.prs / f"pr-{pr_number}" / "pr.json"
    if not pr_json_path.exists():
        return None
    try:
        with pr_json_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return parse_iso_timestamp(data.get("packet_built_at"))


def _read_packet_turn_cap_multiplier(self, pr_number: int) -> int:
    pr_json_path = self.paths.prs / f"pr-{pr_number}" / "pr.json"
    if not pr_json_path.exists():
        return 1
    try:
        with pr_json_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return 1
    if not isinstance(data, dict):
        return 1
    value = data.get("review_turn_cap_structure_multiplier", 1)
    if not isinstance(value, int) or isinstance(value, bool):
        return 1
    return max(value, 1)


def _read_packet_template_sha(self, pr_number: int) -> str | None:
    pr_json_path = self.paths.prs / f"pr-{pr_number}" / "pr.json"
    if not pr_json_path.exists():
        return None
    try:
        with pr_json_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("prompt_template_sha")
    return str(value) if value is not None else None


def _packet_template_current(self, pr_number: int) -> bool:
    packet_template_sha = self._read_packet_template_sha(pr_number)
    if packet_template_sha is None:
        return True
    return packet_template_sha == self._review_template_sha()


def _packet_body_current(self, pr_number: int, pr: dict) -> bool:
    if "body" not in pr:
        return True
    packet_body = self._read_packet_body(pr_number)
    if packet_body is None:
        return False
    return _wf._body_content_sha256(packet_body) == _wf._body_content_sha256(pr.get("body"))


def _read_packet_diff(self, pr_number: int) -> str | None:
    diff_path = self.paths.prs / f"pr-{pr_number}" / "diff.patch"
    if not diff_path.exists():
        return None
    try:
        return diff_path.read_text(encoding="utf-8")
    except OSError:
        return None


def _comment_pr(self, pr_number: int, summary: str) -> None:
    pr_dir = self.paths.prs / f"pr-{pr_number}"
    body_path = pr_dir / "review-comment.md"
    body_path.write_text(f"{_wf.ORCHESTRATOR_COMMENT_MARKER}\n{summary}", encoding="utf-8")
    self.gh.pr_comment(pr_number, body_path)


@as_staticmethod
def _diff_unavailable_no_packet_result(pr_number: int, issue_number: int | None) -> CommandResult:
    return CommandResult(
        False,
        (
            f"PR #{pr_number}: diff unavailable (fetch failed, local-git "
            "fallback exhausted); packet not built, retries next pass"
        ),
        {
            "pr": pr_number,
            "issue": issue_number,
            "reason": "diff_unavailable",
        },
    )
