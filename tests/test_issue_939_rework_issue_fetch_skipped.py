from __future__ import annotations

import sys
from pathlib import Path

from charlie_work.config import DevinConfig, OrchestratorConfig, WorkerRoleConfig
from charlie_work.github import GitHubError
from charlie_work.instrumentation import _classify_level
from charlie_work.paths import runtime_paths
from charlie_work.state import StateLockBusy, load_state, save_state, state_lock
from charlie_work.workflow import (
    OrchestratorApp,
    _build_rework_issue_fetch_skip_payload,
)

from _fakes_github import FakeGitHub


def _make_app(tmp_path: Path, fake_gh: FakeGitHub, **kwargs) -> tuple[OrchestratorApp, object]:
    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                "python",
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            ),
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, **kwargs)
    return app, paths


class FakeGitHubIssueViewFailing(FakeGitHub):
    def __init__(self, message: str = "gh unavailable") -> None:
        super().__init__()
        self._message = message

    def issue_view(self, number: int):
        raise GitHubError(self._message)


def _seed_rework_requested_issue(paths, number: int = 123) -> None:
    with state_lock(paths.state_file):
        state = load_state(paths.state_file)
        state["issues"][str(number)] = {
            "number": number,
            "title": f"Fix {number}",
            "url": f"https://example.test/issues/{number}",
            "status": "rework_requested",
        }
        save_state(paths.state_file, state)


def test_rework_issue_fetch_skipped_records_warning_event(tmp_path: Path) -> None:
    paths = runtime_paths(tmp_path, OrchestratorConfig().runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.ensure()
    fake_gh = FakeGitHubIssueViewFailing("gh: command not found")
    _seed_rework_requested_issue(paths, 123)
    app, _ = _make_app(tmp_path, fake_gh)

    result = app.dispatch_rework()

    assert result.ok is True
    assert result.data["selected_count"] == 0
    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "rework_issue_fetch_skipped"]
    assert len(events) == 1, (
        f"expected exactly one rework_issue_fetch_skipped event, got {len(events)}"
    )
    payload = events[0]["payload"]
    assert payload["issue_numbers"] == [123]
    assert payload["reason"] == "gh: command not found"
    assert payload["error_type"] == "GitHubError"
    assert payload["issue_numbers_truncated"] == 0


def test_rework_issue_fetch_skipped_fires_once_per_pass_not_deduped(tmp_path: Path) -> None:
    paths = runtime_paths(tmp_path, OrchestratorConfig().runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.ensure()
    fake_gh = FakeGitHubIssueViewFailing("gh: command not found")
    _seed_rework_requested_issue(paths, 123)
    app, _ = _make_app(tmp_path, fake_gh)

    app.dispatch_rework()
    app.dispatch_rework()
    app.dispatch_rework()

    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "rework_issue_fetch_skipped"]
    assert len(events) == 3, (
        f"expected 3 rework_issue_fetch_skipped events across 3 calls, got {len(events)}"
    )


def test_rework_issue_fetch_skip_payload_caps_issue_numbers() -> None:
    failures = [(n, GitHubError(f"err {n}")) for n in range(1, 26)]
    payload = _build_rework_issue_fetch_skip_payload(failures, max_issue_numbers=20)

    assert payload["issue_numbers"] == list(range(1, 21))
    assert payload["issue_numbers_truncated"] == 5
    assert payload["reason"] == "err 1"
    assert payload["error_type"] == "GitHubError"


def test_rework_issue_fetch_skip_payload_truncates_long_reason() -> None:
    long_message = "x" * 1000
    failures = [(1, GitHubError(long_message))]
    payload = _build_rework_issue_fetch_skip_payload(failures, reason_chars=300)

    assert len(payload["reason"]) == 300
    assert payload["reason"].endswith("...")
    assert payload["reason"] == "x" * 297 + "..."


def test_rework_issue_fetch_skipped_classified_as_warning() -> None:
    assert _classify_level("rework_issue_fetch_skipped") == "warning"


def test_rework_issue_fetch_skipped_lock_busy_does_not_defer_healthy_candidate(
    tmp_path: Path, monkeypatch
) -> None:
    import charlie_work.workflow as workflow_module

    class ReworkGitHubMixedFetch(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.issues[0]["labels"] = [{"name": "agent:needs-rework"}]
            self.issues.append(
                {
                    "number": 999,
                    "title": "Other broken issue",
                    "url": "https://example.test/issues/999",
                    "body": "Also broken",
                    "labels": [{"name": "agent:needs-rework"}],
                    "state": "OPEN",
                }
            )
            self.prs.append(
                {
                    "number": 457,
                    "title": "Fix #999: other",
                    "url": "https://example.test/pull/457",
                    "headRefName": "agent/issue-999-other",
                    "baseRefName": "main",
                    "headRefOid": "sha-def999",
                    "mergeStateStatus": "CLEAN",
                    "body": "Closes #999\n\nTests: regression coverage added.",
                    "labels": [],
                    "isCrossRepository": False,
                    "state": "OPEN",
                }
            )

        def issue_view(self, number: int):
            if number == 999:
                raise GitHubError("gh: transient outage")
            return super().issue_view(number)

    config = OrchestratorConfig(
        devin=DevinConfig(
            dispatch_command=(
                sys.executable,
                "-c",
                "import sys; print(sys.argv[1])",
                "{issue_number}",
            ),
        ),
        worker=WorkerRoleConfig(harness="command"),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.ensure()
    _seed_rework_requested_issue(paths, 123)
    _seed_rework_requested_issue(paths, 999)

    fake_gh = ReworkGitHubMixedFetch()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    pr_dir = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456"
    pr_dir.mkdir(parents=True)
    (pr_dir / "rework-prompt.md").write_text("Fix the issues", encoding="utf-8")

    real_build_payload = workflow_module._build_rework_issue_fetch_skip_payload
    real_state_lock = workflow_module.state_lock
    armed = {"value": False}
    payload_built = {"value": False}

    def fake_build_payload(*args, **kwargs):
        result = real_build_payload(*args, **kwargs)
        armed["value"] = True
        payload_built["value"] = True
        return result

    def fake_state_lock(*args, **kwargs):
        if armed["value"]:
            armed["value"] = False
            raise StateLockBusy("state lock held (simulated contention)")
        return real_state_lock(*args, **kwargs)

    monkeypatch.setattr(
        workflow_module, "_build_rework_issue_fetch_skip_payload", fake_build_payload
    )
    monkeypatch.setattr(workflow_module, "state_lock", fake_state_lock)

    result = app.dispatch_rework()

    assert payload_built["value"] is True
    assert armed["value"] is False, "the armed StateLockBusy was never consumed"

    assert result.data.get("state_lock_busy") is not True
    assert result.data.get("deferred_reason") != "state_lock_busy"
    assert "state lock held" not in result.message

    assert result.ok is True
    assert result.data["selected_count"] == 1
    dispatched_numbers = {s["issue_number"] for s in result.data["sessions"]}
    assert dispatched_numbers == {123}

    state_after = load_state(paths.state_file)
    events = [e for e in state_after["events"] if e["kind"] == "rework_issue_fetch_skipped"]
    assert events == []
