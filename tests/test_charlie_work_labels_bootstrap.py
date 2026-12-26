from __future__ import annotations

import dataclasses
from pathlib import Path
from _fakes_github import FakeGitHub
from charlie_work.config import (
    LabelConfig,
    OrchestratorConfig,
)
from charlie_work.instrumentation import query_events
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp


def test_bootstrap_labels_creates_every_configured_label(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.bootstrap_labels()

    created = {name for name, _color, _desc in fake_gh.labels_created}
    assert created == set(config.labels.all)
    assert all(desc for _n, _c, desc in fake_gh.labels_created)
    assert result.ok is True
    assert result.data["missing"] == []


def test_bootstrap_labels_descriptions_fit_github_limit(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    app.bootstrap_labels()

    too_long = {name: desc for name, _color, desc in fake_gh.labels_created if len(desc) > 100}
    assert too_long == {}


def test_bootstrap_labels_fails_when_creation_silently_missed(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class FailingCreateGitHub(FakeGitHub):
        def label_create(self, label: str, color: str, description: str) -> None:
            pass

        def label_list(self) -> list[dict[str, object]]:
            return []

    fake_gh = FailingCreateGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.bootstrap_labels()

    assert result.ok is False
    assert result.data["missing"] == config.labels.all


def test_bootstrap_labels_fails_when_label_list_raises(tmp_path: Path) -> None:
    from charlie_work.github import GitHubError

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    class ErrorListGitHub(FakeGitHub):
        def label_list(self) -> list[dict[str, object]]:
            raise GitHubError("could not list labels: HTTP 401")

    fake_gh = ErrorListGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.bootstrap_labels()

    assert result.ok is False
    assert "verification failed" in result.message


def test_ensure_labels_creates_every_configured_label(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.ensure_labels()

    created = {name for name, _color, _desc in fake_gh.labels_created}
    assert created == set(config.labels.all)
    assert result.ok is True
    assert result.data["missing"] == []
    ok_events = query_events(paths.state_file, kind="label_ensure_ok")
    assert len(ok_events) == 1, ok_events
    assert ok_events[0]["level"] == "info"


def test_ensure_labels_extra_labelconfig_field_is_ensured(tmp_path: Path) -> None:
    @dataclasses.dataclass(frozen=True)
    class _ExtraLabelConfig(LabelConfig):
        extra_label: str = "agent:extra-test-field"

        @property
        def all(self) -> list[str]:
            return [*LabelConfig.all.fget(self), self.extra_label]  # type: ignore[misc]

    config = OrchestratorConfig(labels=_ExtraLabelConfig())
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.ensure_labels()

    created = {name for name, _color, _desc in fake_gh.labels_created}
    assert "agent:extra-test-field" in created
    assert created == set(config.labels.all)
    assert result.ok is True


def test_ensure_labels_removal_of_field_does_not_delete(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    orphan = "agent:removed-from-config"
    fake_gh.labels_created.append((orphan, "5319E7", "orphaned label"))
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.ensure_labels()

    assert result.ok is True
    live = {str(item.get("name") or "") for item in fake_gh.label_list()}
    assert orphan in live


def test_ensure_labels_records_incomplete_event_on_missing(tmp_path: Path) -> None:
    class _FailingCreateGitHub(FakeGitHub):
        def label_create(self, label: str, color: str, description: str) -> None:
            pass

        def label_list(self) -> list[dict[str, object]]:
            return []

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, _FailingCreateGitHub())

    result = app.ensure_labels()

    assert result.ok is False
    assert result.data["missing"] == config.labels.all
    incomplete = query_events(paths.state_file, kind="label_ensure_incomplete")
    assert len(incomplete) == 1, incomplete
    assert incomplete[0]["level"] == "warning"


def test_ensure_labels_records_failed_event_on_list_error(tmp_path: Path) -> None:
    from charlie_work.github import GitHubError

    class _ErrorListGitHub(FakeGitHub):
        def label_list(self) -> list[dict[str, object]]:
            raise GitHubError("could not list labels: HTTP 401")

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, _ErrorListGitHub())

    result = app.ensure_labels()

    assert result.ok is False
    assert "verification failed" in result.message
    failed = query_events(paths.state_file, kind="label_ensure_failed")
    assert len(failed) == 1, failed
    assert failed[0]["level"] == "error"


def test_ensure_labels_never_raises_on_unexpected_exception(tmp_path: Path) -> None:
    class _RaisingCreateGitHub(FakeGitHub):
        def label_create(self, label: str, color: str, description: str) -> None:
            raise RuntimeError("boom")

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, _RaisingCreateGitHub())

    result = app.ensure_labels()

    assert result.ok is False
    failed = query_events(paths.state_file, kind="label_ensure_failed")
    assert len(failed) == 1, failed
    assert failed[0]["level"] == "error"
    assert "RuntimeError" in failed[0]["payload"]["error"]


def test_ensure_labels_no_remote_backend_reports_ok(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    gh = LocalFileGitHub(repo_root=tmp_path, issues_dir=issues_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh)

    result = app.ensure_labels()

    assert result.ok is True
    assert result.data["missing"] == []
    ok_events = query_events(paths.state_file, kind="label_ensure_ok")
    assert len(ok_events) == 1, ok_events
    assert ok_events[0]["level"] == "info"
    assert query_events(paths.state_file, kind="label_ensure_incomplete") == []


def test_bootstrap_labels_no_remote_backend_reports_ok(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    issues_dir = tmp_path / "issues"
    issues_dir.mkdir()
    gh = LocalFileGitHub(repo_root=tmp_path, issues_dir=issues_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh)

    result = app.bootstrap_labels()

    assert result.ok is True
    assert result.data["missing"] == []
