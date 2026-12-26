from __future__ import annotations

from charlie_work.attachment_budget_prompt import render_attachment_budget_section
from charlie_work.attachment_contracts import baseline as attachment_baseline
from charlie_work.attachment_contracts import baseline_dir as attachment_baseline_dir
from charlie_work.attachment_contracts import hook_entry as attachment_hook_entry
from charlie_work.attachment_contracts.model import AdvisoryRecord
from charlie_work.attachment_contracts.review_delta import (
    BudgetSection,
    build_budget_findings,
    reconstruct_baseline_dir_head,
    reconstruct_baseline_head_text,
)
from charlie_work.checks import compute_ratchetable_points
from charlie_work.janitor import _diff_content_signature, iter_diff_files


def _build_attachment_budget_section(self, diff: str, pr_number: int) -> str:
    def _head_document_for_dir_baseline(
        base_files: dict[str, str] | None,
    ) -> tuple[dict[str, object] | None, bool]:
        if base_files is None:
            return None, True
        head_files = reconstruct_baseline_dir_head(
            base_files, diff, dir_prefix=attachment_baseline.BASELINE_DIRNAME
        )
        if head_files is None:
            return None, True
        try:
            return attachment_baseline_dir.load_files(head_files), False
        except attachment_baseline.TamperError:
            return None, False

    def _head_document_for_file_baseline(
        base_text: str | None,
    ) -> tuple[dict[str, object] | None, bool]:
        file_diff_lines: list[str] = []
        is_new_baseline_file = False
        for name, is_new, hunks in iter_diff_files(diff):
            if name == attachment_baseline.BASELINE_FILENAME:
                file_diff_lines = hunks
                is_new_baseline_file = is_new
                break
        head_text = reconstruct_baseline_head_text(
            None if is_new_baseline_file else base_text,
            "\n".join(file_diff_lines),
        )
        if head_text is None:
            return None, True
        try:
            return attachment_baseline.loads(head_text), False
        except attachment_baseline.TamperError:
            return None, False

    marker_path = attachment_baseline_dir.find_baseline(self.repo_root)
    if marker_path is None:
        return ""
    is_dir_baseline = marker_path.name == attachment_baseline.BASELINE_DIRNAME

    changed_files = _diff_content_signature(diff).changed_files
    if is_dir_baseline:
        dir_prefix = attachment_baseline.BASELINE_DIRNAME + "/"
        baseline_touched = any(path.startswith(dir_prefix) for path in changed_files)
    else:
        baseline_touched = attachment_baseline.BASELINE_FILENAME in changed_files

    try:
        base_document: dict[str, object] | None = attachment_baseline_dir.load(marker_path)
        base_entries = attachment_baseline.entries_of(base_document)
    except (attachment_baseline.TamperError, OSError):
        base_document = None
        base_entries = ()
    hosts_baselined = changed_files & {entry.file for entry in base_entries}

    if not (baseline_touched or hosts_baselined):
        return ""

    head_unreadable = False
    if not baseline_touched:
        head_document = base_document
    elif is_dir_baseline:
        try:
            base_files: dict[str, str] | None = attachment_baseline_dir.read_files(marker_path)
        except (attachment_baseline.TamperError, OSError):
            base_files = None
        head_document, head_unreadable = _head_document_for_dir_baseline(base_files)
    else:
        try:
            base_text: str | None = marker_path.read_text(encoding="utf-8")
        except OSError:
            base_text = None
        head_document, head_unreadable = _head_document_for_file_baseline(base_text)

    if head_unreadable:
        section = BudgetSection(
            bumps=(),
            blocking_bumps=(),
            saturated_touched=(),
            redirects_not_taken=(),
            head_unreadable=True,
            advisories_unavailable=False,
        )
    else:
        advisories: tuple[AdvisoryRecord, ...] | None
        pr_comment_advisories = self._read_advisories_from_pr_comment(pr_number)
        if pr_comment_advisories is not None:
            advisories = pr_comment_advisories
        elif attachment_hook_entry.advisory_log_exists(self.repo_root):
            advisories = attachment_hook_entry.read_advisories(self.repo_root)
        else:
            advisories = None
        ratchetable = compute_ratchetable_points(
            self.repo_root, diff, head_document, hosts_baselined, changed_files
        )
        section = build_budget_findings(
            base_document=base_document,
            head_document=head_document,
            changed_files=changed_files,
            baseline_touched=baseline_touched,
            advisories=advisories,
            ratchetable=ratchetable,
        )

    return render_attachment_budget_section(section)
