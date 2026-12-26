from __future__ import annotations

from charlie_work.command_result import CommandResult
from charlie_work.merge_path.preview import preview_merge_ready


def _merge_ready_dry_run(
    self,
    pr_number: int,
    *,
    merge: bool | None = None,
    merge_train_head: int | None = None,
) -> CommandResult:
    return preview_merge_ready(self, pr_number, merge=merge, merge_train_head=merge_train_head)
