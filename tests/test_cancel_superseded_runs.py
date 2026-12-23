from __future__ import annotations

from pathlib import Path

from _fakes_github import FakeGitHub


def test_cancel_superseded_runs_no_workflow_name(tmp_path: Path) -> None:
    from charlie_work.github import cancel_superseded_runs

    fake_gh = FakeGitHub()
    result = cancel_superseded_runs(fake_gh, "main", "")
    assert result["errors"] == ["workflow_name is empty - cannot cancel runs"]
    assert result["total_queued"] == 0
    assert result["kept"] == 0
    assert result["cancelled"] == 0


def test_cancel_superseded_runs_no_queued_runs(tmp_path: Path) -> None:
    from charlie_work.github import cancel_superseded_runs

    class FakeGitHubWithEmptyRuns(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.runs_response = []

    fake_gh = FakeGitHubWithEmptyRuns()
    result = cancel_superseded_runs(fake_gh, "main", "test-workflow")
    assert result["total_queued"] == 0
    assert result["kept"] == 0
    assert result["cancelled"] == 0
    assert result["cancelled_run_ids"] == []
    assert result["errors"] == []


def test_cancel_superseded_runs_one_queued_run(tmp_path: Path) -> None:
    from charlie_work.github import cancel_superseded_runs

    class FakeGitHubWithOneRun(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.runs_response = [
                {
                    "databaseId": 123,
                    "status": "queued",
                    "createdAt": "2026-07-09T00:00:00Z",
                    "headBranch": "main",
                }
            ]

    fake_gh = FakeGitHubWithOneRun()
    result = cancel_superseded_runs(fake_gh, "main", "test-workflow")
    assert result["total_queued"] == 1
    assert result["kept"] == 1
    assert result["cancelled"] == 0
    assert result["cancelled_run_ids"] == []
    assert result["errors"] == []


def test_cancel_superseded_runs_multiple_queued_runs(tmp_path: Path) -> None:
    from charlie_work.github import cancel_superseded_runs

    class FakeGitHubWithMultipleRuns(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.runs_response = [
                {
                    "databaseId": 123,
                    "status": "queued",
                    "createdAt": "2026-07-09T00:00:00Z",
                    "headBranch": "main",
                },
                {
                    "databaseId": 124,
                    "status": "queued",
                    "createdAt": "2026-07-09T01:00:00Z",
                    "headBranch": "main",
                },
                {
                    "databaseId": 125,
                    "status": "queued",
                    "createdAt": "2026-07-09T02:00:00Z",
                    "headBranch": "main",
                },
            ]
            self.cancelled_runs = []

        def run(self, args, *, json_output=False, allow_failure=False):
            if "cancel" in args:
                run_id = int(args[-1])
                self.cancelled_runs.append(run_id)
                return "Cancelled"
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    fake_gh = FakeGitHubWithMultipleRuns()
    result = cancel_superseded_runs(fake_gh, "main", "test-workflow")
    assert result["total_queued"] == 3
    assert result["kept"] == 1
    assert result["cancelled"] == 2
    assert result["cancelled_run_ids"] == [124, 123]
    assert result["errors"] == []
    assert 123 in fake_gh.cancelled_runs
    assert 124 in fake_gh.cancelled_runs
    assert 125 not in fake_gh.cancelled_runs


def test_cancel_superseded_runs_ignores_in_progress(tmp_path: Path) -> None:
    from charlie_work.github import cancel_superseded_runs

    class FakeGitHubWithInProgress(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.runs_response = [
                {
                    "databaseId": 123,
                    "status": "queued",
                    "createdAt": "2026-07-09T00:00:00Z",
                    "headBranch": "main",
                },
                {
                    "databaseId": 124,
                    "status": "in_progress",
                    "createdAt": "2026-07-09T01:00:00Z",
                    "headBranch": "main",
                },
            ]

    fake_gh = FakeGitHubWithInProgress()
    result = cancel_superseded_runs(fake_gh, "main", "test-workflow")
    assert result["total_queued"] == 1
    assert result["kept"] == 1
    assert result["cancelled"] == 0
    assert result["cancelled_run_ids"] == []
    assert result["errors"] == []


def test_cancel_superseded_runs_handles_cancel_error(tmp_path: Path) -> None:
    from charlie_work.github import cancel_superseded_runs

    class FakeGitHubWithCancelError(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.runs_response = [
                {
                    "databaseId": 123,
                    "status": "queued",
                    "createdAt": "2026-07-09T00:00:00Z",
                    "headBranch": "main",
                },
                {
                    "databaseId": 124,
                    "status": "queued",
                    "createdAt": "2026-07-09T01:00:00Z",
                    "headBranch": "main",
                },
            ]

        def run(self, args, *, json_output=False, allow_failure=False):
            if "cancel" in args and args[-1] == "123":
                return None
            elif "cancel" in args:
                return "Cancelled"
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    fake_gh = FakeGitHubWithCancelError()
    result = cancel_superseded_runs(fake_gh, "main", "test-workflow")
    assert result["total_queued"] == 2
    assert result["kept"] == 1
    assert result["cancelled"] == 0
    assert result["cancelled_run_ids"] == []
    assert len(result["errors"]) == 1
    assert "Failed to cancel run 123" in result["errors"][0]


def test_cancel_superseded_runs_handles_list_error(tmp_path: Path) -> None:
    from charlie_work.github import cancel_superseded_runs, GitHubError

    class FakeGitHubWithListError(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()

        def run(self, args, *, json_output=False, allow_failure=False):
            if "run" in args and "list" in args:
                raise GitHubError("List failed")
            return super().run(args, json_output=json_output, allow_failure=allow_failure)

    fake_gh = FakeGitHubWithListError()
    result = cancel_superseded_runs(fake_gh, "main", "test-workflow")
    assert result["total_queued"] == 0
    assert result["kept"] == 0
    assert result["cancelled"] == 0
    assert len(result["errors"]) == 1
    assert "GitHub API error" in result["errors"][0]
