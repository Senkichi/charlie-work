"""``FakeGitHubWithRerunCapture`` -- the ``gh run rerun``-capturing fake.

Split out of ``tests/_fakes_github.py`` (issue #1936 rework): adding the
configurable ``workflow_runs`` probe payload tipped the shared fake module
over the repo's 800-line file-size cap, and ``file_size_ratchet_baseline``
marks are lowered-only by ``scripts/refresh_file_size_ratchet.py`` -- never
raised by a feature diff. The class keeps the same name and semantics;
importers switch to ``_fakes_github_rerun``.
"""

from __future__ import annotations

from typing import Any

from _fakes_github import FakeGitHubWithChecks
from _fakes_github_ops import op_failed, op_ok
from charlie_work.github_capabilities._base import GitHubRunResult
from charlie_work.github_capabilities.workflow_runs import RunCommand


class FakeGitHubWithRerunCapture(FakeGitHubWithChecks):
    """FakeGitHub that captures gh run rerun calls and can simulate failures."""

    def __init__(
        self,
        checks: list[dict[str, Any]] | None = None,
        *,
        rerun_ok: bool = True,
        rerun_error: str = "This workflow run cannot be retried",
        workflow_runs: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(checks)
        self.rerun_ok = rerun_ok
        self.rerun_error = rerun_error
        self.rerun_calls: list[list[str]] = []
        # Issue #1936: configurable workflow_runs_for_head payload so tests
        # can flip the containing run between in-progress and terminal.
        # None means "probe not configured" -> returns None (probe failure),
        # which the driver fails open on.
        self.workflow_runs = workflow_runs
        self.workflow_runs_calls: list[str] = []

    def workflow_runs_for_head(self, head_sha: str) -> list[dict[str, Any]] | None:
        self.workflow_runs_calls.append(head_sha)
        return self.workflow_runs

    def workflow_run_command(self, run_id: int, command: RunCommand) -> GitHubRunResult:
        if command in ("rerun", "rerun_failed"):
            argv = ["run", "rerun", str(run_id)]
            if command == "rerun_failed":
                argv.append("--failed")
            self.rerun_calls.append(argv)
            if self.rerun_ok:
                return op_ok("")
            return op_failed(self.rerun_error)
        return super().workflow_run_command(run_id, command)
