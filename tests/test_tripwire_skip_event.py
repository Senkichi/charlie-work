from __future__ import annotations

from pathlib import Path

from charlie_work import github as github_module
from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import _classify_level
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state
from charlie_work.workflow import OrchestratorApp, UNAUTHORIZED_MERGE_BASELINE_KEY

from _fakes_github import FakeGitHub
from _merge_tripwire_fixtures import _arm_unauthorized_merge_tripwire, _merged_worker_pr


def _make_app(tmp_path: Path, fake_gh: FakeGitHub, **kwargs) -> tuple[OrchestratorApp, object]:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh, **kwargs)
    return app, paths


class FakeGitHubFailingMergedList(FakeGitHub):
    def __init__(self, message: str = "gh unavailable") -> None:
        super().__init__()
        self._message = message

    def merged_pr_list(self):
        raise github_module.GitHubError(self._message)


def test_detect_unauthorized_merges_returns_empty_and_records_one_skip_event(
    tmp_path: Path,
) -> None:
    fake_gh = FakeGitHubFailingMergedList()
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    result = app._detect_unauthorized_merges(None)

    assert result == []
    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_check_skipped"]
    assert len(events) == 1, (
        f"expected exactly one unauthorized_merge_check_skipped event, got {len(events)}"
    )


def test_skip_event_payload_carries_exception_text_and_class_name(tmp_path: Path) -> None:
    fake_gh = FakeGitHubFailingMergedList("gh: command not found")
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(None)

    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_check_skipped"]
    payload = events[0]["payload"]
    assert payload["reason"] == "gh: command not found"
    assert payload["error_type"] == "GitHubError"


def test_classify_level_check_skipped_is_warning_contrasted_with_detected_error() -> None:
    assert _classify_level("unauthorized_merge_check_skipped") == "warning"
    assert _classify_level("unauthorized_merge_detected") == "error"


def test_skip_event_fires_once_per_pass_not_deduped_across_passes(tmp_path: Path) -> None:
    fake_gh = FakeGitHubFailingMergedList()
    app, paths = _make_app(tmp_path, fake_gh)
    _arm_unauthorized_merge_tripwire(paths)

    app._detect_unauthorized_merges(None)
    app._detect_unauthorized_merges(None)
    app._detect_unauthorized_merges(None)

    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_check_skipped"]
    assert len(events) == 3, (
        f"expected 3 unauthorized_merge_check_skipped events across 3 raising "
        f"calls (once per pass, not deduped), got {len(events)}"
    )


def test_skip_event_writes_nothing_in_dry_run(tmp_path: Path) -> None:
    fake_gh = FakeGitHubFailingMergedList()
    app, paths = _make_app(tmp_path, fake_gh, dry_run=True)
    _arm_unauthorized_merge_tripwire(paths)

    result = app._detect_unauthorized_merges(None)

    assert result == []
    state = load_state(paths.state_file)
    events = [e for e in state["events"] if e["kind"] == "unauthorized_merge_check_skipped"]
    assert events == [], "dry-run must not emit unauthorized_merge_check_skipped"
    assert "events" not in state or events == []


def test_skip_path_does_not_arm_the_baseline(tmp_path: Path) -> None:
    fake_gh = FakeGitHubFailingMergedList()
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app._detect_unauthorized_merges(None)

    state = load_state(paths.state_file)
    assert UNAUTHORIZED_MERGE_BASELINE_KEY not in state, (
        "a skipped check must never arm the baseline -- that would exempt real "
        "history the control never actually saw"
    )

    app.gh = FakeGitHub()  # type: ignore[assignment]
    assert app._detect_unauthorized_merges([_merged_worker_pr(101, 91, "sha-101")]) == []
    assert load_state(paths.state_file)[UNAUTHORIZED_MERGE_BASELINE_KEY]["pre_existing_prs"] == [
        101
    ]
