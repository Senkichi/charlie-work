from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from _fakes_github_ops import op_ok

from charlie_work import status_snapshot
from charlie_work.cli import build_parser, run_fleet_status
from charlie_work.config import (
    ConfigError,
    DeescalationConfig,
    MainCiReclaimConfig,
    OrchestratorConfig,
    ReconcilePassConfig,
    WorktreeReclamationConfig,
    build_config_from_data,
)
from charlie_work.layout import status_snapshot_path
from charlie_work.paths import runtime_paths
from charlie_work.state import empty_state, save_state
from charlie_work.workflow import OrchestratorApp


class _FakeGitHub:
    def __init__(self) -> None:
        self.issues = [
            {
                "number": 123,
                "title": "Fix search",
                "url": "https://example.test/issues/123",
                "body": "Search is broken",
                "labels": [{"name": "automated-ready"}],
                "state": "OPEN",
            }
        ]
        self.prs: list[dict] = []
        self.issue_list_calls = 0

    def issue_list(self, labels=None, state=None):
        self.issue_list_calls += 1
        if isinstance(labels, str):
            return [
                issue
                for issue in self.issues
                if labels in {label["name"] for label in issue.get("labels", [])}
            ]
        elif labels:
            return [
                issue
                for issue in self.issues
                if any(
                    label in {label_obj["name"] for label_obj in issue.get("labels", [])}
                    for label in labels
                )
            ]
        return self.issues

    def pr_list(self):
        return [pr for pr in self.prs if pr.get("state", "OPEN").upper() == "OPEN"]

    def merged_pr_list(self):
        return [pr for pr in self.prs if pr.get("state", "OPEN").upper() == "MERGED"]

    def check_graphql_rate_limit(self, threshold: int) -> tuple[bool, int, int | None]:
        return (True, 10000, 0)

    def issue_blocked_by(self, issue_number: int):
        return op_ok([])


def _make_app(tmp_path: Path, *, ttl: int = 900) -> tuple[OrchestratorApp, _FakeGitHub]:
    config = OrchestratorConfig()
    if ttl != config.runtime.status_snapshot_ttl_seconds:
        from dataclasses import replace

        config = replace(config, runtime=replace(config.runtime, status_snapshot_ttl_seconds=ttl))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, gh)
    return app, gh


def _write_snapshot(tmp_path: Path, data: dict, *, age_seconds: float = 0.0) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    snapshot_path = status_snapshot_path(paths.root)
    written_at = datetime.now(UTC) - timedelta(seconds=age_seconds)
    envelope = {"snapshot_written_at": written_at.isoformat(), "data": data}
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = snapshot_path.with_suffix(snapshot_path.suffix + ".tmp")
    tmp.write_text(json.dumps(envelope, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(snapshot_path)


def test_status_serves_from_fresh_snapshot(tmp_path: Path) -> None:
    app, gh = _make_app(tmp_path)
    cached_data = {"ready_issue_count": 42, "available_issue_count": 7, "issues": []}
    _write_snapshot(tmp_path, cached_data, age_seconds=10)

    result = app.status()

    assert result.ok is True
    assert result.data["ready_issue_count"] == 42
    assert result.data["available_issue_count"] == 7
    assert gh.issue_list_calls == 0


def test_status_cache_hit_message(tmp_path: Path) -> None:
    app, _gh = _make_app(tmp_path)
    _write_snapshot(tmp_path, {"ready_issue_count": 1}, age_seconds=5)

    result = app.status()

    assert "cached" in result.message


def test_status_falls_back_when_snapshot_missing(tmp_path: Path) -> None:
    app, gh = _make_app(tmp_path)

    result = app.status()

    assert result.ok is True
    assert gh.issue_list_calls > 0
    assert result.data["ready_issue_count"] == 1


def test_status_falls_back_when_snapshot_stale(tmp_path: Path) -> None:
    app, gh = _make_app(tmp_path, ttl=60)
    _write_snapshot(tmp_path, {"ready_issue_count": 99}, age_seconds=120)

    result = app.status()

    assert result.ok is True
    assert gh.issue_list_calls > 0
    assert result.data["ready_issue_count"] == 1


def test_status_falls_back_when_snapshot_corrupt(tmp_path: Path) -> None:
    app, gh = _make_app(tmp_path)
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    snapshot_path = status_snapshot_path(paths.root)
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text("{not valid json", encoding="utf-8")

    result = app.status()

    assert result.ok is True
    assert gh.issue_list_calls > 0


def test_status_ttl_zero_disables_cache(tmp_path: Path) -> None:
    app, gh = _make_app(tmp_path, ttl=0)
    _write_snapshot(tmp_path, {"ready_issue_count": 99}, age_seconds=0)

    result = app.status()

    assert result.ok is True
    assert gh.issue_list_calls > 0
    assert result.data["ready_issue_count"] == 1


def test_status_use_cache_false_bypasses_cache(tmp_path: Path) -> None:
    app, gh = _make_app(tmp_path)
    _write_snapshot(tmp_path, {"ready_issue_count": 99}, age_seconds=0)

    result = app.status(use_cache=False)

    assert result.ok is True
    assert gh.issue_list_calls > 0
    assert result.data["ready_issue_count"] == 1


def test_write_status_snapshot_creates_valid_file(tmp_path: Path) -> None:
    app, _gh = _make_app(tmp_path)

    status_snapshot.write_status_snapshot(app)

    snapshot_path = status_snapshot.snapshot_path(app.paths.root)
    assert snapshot_path.exists()
    envelope = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert "snapshot_written_at" in envelope
    assert isinstance(envelope["snapshot_written_at"], str)
    assert isinstance(envelope["data"], dict)
    assert envelope["data"]["ready_issue_count"] == 1


def test_write_then_read_roundtrip(tmp_path: Path) -> None:
    app, gh = _make_app(tmp_path)

    result_live = app.status()
    assert gh.issue_list_calls > 0

    status_snapshot.write_status_snapshot(app)
    calls_after_write = gh.issue_list_calls

    result_cached = app.status()
    assert gh.issue_list_calls == calls_after_write
    assert result_cached.data["ready_issue_count"] == result_live.data["ready_issue_count"]
    assert result_cached.data["snapshot_written_at"] is not None
    assert result_cached.data["cache_age_seconds"] is not None
    assert result_live.data["snapshot_written_at"] is None
    assert result_live.data["cache_age_seconds"] is None


def test_write_status_snapshot_does_not_recurse(tmp_path: Path) -> None:
    app, gh = _make_app(tmp_path)
    _write_snapshot(tmp_path, {"ready_issue_count": 999}, age_seconds=999)

    status_snapshot.write_status_snapshot(app)

    snapshot_path = status_snapshot.snapshot_path(app.paths.root)
    envelope = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert envelope["data"]["ready_issue_count"] == 1
    assert gh.issue_list_calls > 0


def test_status_cached_data_includes_freshness_fields(tmp_path: Path) -> None:
    app, _gh = _make_app(tmp_path)
    _write_snapshot(tmp_path, {"ready_issue_count": 5}, age_seconds=30)

    result = app.status()

    assert result.ok is True
    assert result.data["snapshot_written_at"] is not None
    assert 25 <= result.data["cache_age_seconds"] <= 60


def test_status_live_data_includes_null_freshness_fields(tmp_path: Path) -> None:
    app, _gh = _make_app(tmp_path)

    result = app.status()

    assert result.ok is True
    assert result.data["snapshot_written_at"] is None
    assert result.data["cache_age_seconds"] is None


def _build_loop_app(root: Path, *, dry_run: bool) -> OrchestratorApp:
    from _fakes_github import FakeGitHub

    config = OrchestratorConfig(
        deescalation=DeescalationConfig(enabled=False),
        worktree_reclamation=WorktreeReclamationConfig(enabled=False),
        main_ci_reclaim=MainCiReclaimConfig(enabled=False),
        reconcile_pass=ReconcilePassConfig(enabled=False),
    )
    paths = runtime_paths(root, config.runtime.state_dir)
    paths.state_file.parent.mkdir(parents=True, exist_ok=True)
    save_state(paths.state_file, empty_state())

    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = []

    app = OrchestratorApp(root, paths, config, fake_gh, dry_run=dry_run)
    sessions_dir = root / ".var" / "charlie-work" / "dispatches" / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    return app


def test_loop_pass_writes_status_snapshot(tmp_path: Path) -> None:
    frozen_now = datetime.now(UTC) + timedelta(hours=1)
    app = _build_loop_app(tmp_path / "live", dry_run=False)
    snapshot_path = status_snapshot.snapshot_path(app.paths.root)

    assert not snapshot_path.exists(), "precondition: no snapshot yet"

    result = app.loop(limit=0, now=frozen_now)

    assert result.ok, f"loop pass must succeed for the snapshot write to run: {result.message}"
    assert snapshot_path.exists(), (
        "a non-dry-run loop pass must write status-snapshot.json so "
        "`fleet status --json` can serve from the cache"
    )
    envelope = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert "snapshot_written_at" in envelope
    assert isinstance(envelope["data"], dict)


def test_loop_pass_dry_run_does_not_write_status_snapshot(tmp_path: Path) -> None:
    frozen_now = datetime.now(UTC) + timedelta(hours=1)
    app = _build_loop_app(tmp_path / "dry", dry_run=True)
    snapshot_path = status_snapshot.snapshot_path(app.paths.root)

    assert not snapshot_path.exists(), "precondition: no snapshot yet"

    result = app.loop(limit=0, now=frozen_now)

    assert result.ok, f"loop pass must succeed even in dry-run: {result.message}"
    assert not snapshot_path.exists(), (
        "a dry_run=True loop pass must not write status-snapshot.json — "
        "the dry-run invariant (cf. #1412, #1413) gates every loop-pass "
        "filesystem write, including the status-snapshot cache"
    )


def test_status_snapshot_ttl_seconds_rejects_non_int() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^runtime\.status_snapshot_ttl_seconds: expected int, got '900' \(str\)$",
    ):
        build_config_from_data({"runtime": {"status_snapshot_ttl_seconds": "900"}})


def test_status_snapshot_ttl_seconds_rejects_bool() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^runtime\.status_snapshot_ttl_seconds: expected int, got True \(bool\)$",
    ):
        build_config_from_data({"runtime": {"status_snapshot_ttl_seconds": True}})


def test_status_snapshot_ttl_seconds_rejects_negative() -> None:
    with pytest.raises(
        ConfigError, match=r"^runtime\.status_snapshot_ttl_seconds: expected >= 0, got -1$"
    ):
        build_config_from_data({"runtime": {"status_snapshot_ttl_seconds": -1}})


def _write_fleet_registry_with_one_repo(tmp_path: Path) -> Path:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir(parents=True, exist_ok=True)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()
    now = datetime.now(UTC)
    entries = {
        "owner/repo": {
            "repo_root": str(repo_root),
            "name_with_owner": "owner/repo",
            "config_path": str(repo_root / "orchestrator.config.yaml"),
            "state_dir": str(repo_root / ".var" / "charlie-work"),
            "first_seen": now.isoformat().replace("+00:00", "Z"),
            "last_seen": now.isoformat().replace("+00:00", "Z"),
        },
    }
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": entries}), encoding="utf-8"
    )
    return repo_root


@contextmanager
def _mock_fleet_status_deps():
    with (
        patch("charlie_work.registered_repos.load_layered_config") as mock_cfg,
        patch("charlie_work.fleet_status.runtime_paths") as mock_paths,
        patch("charlie_work.fleet_status.GitHub") as mock_gh,
        patch("charlie_work.fleet_status.OrchestratorApp") as mock_app,
        patch("charlie_work.fleet_status.compute_api_worker_fleet_report") as mock_report,
    ):
        mock_cfg.return_value = OrchestratorConfig()
        mock_p = MagicMock()
        mock_p.root = Path(".")
        mock_paths.return_value = mock_p
        mock_gh.return_value = MagicMock()
        mock_a = MagicMock()
        mock_a.status.return_value = MagicMock(ok=True, data={"ready_issue_count": 0})
        mock_app.return_value = mock_a
        mock_report.return_value = None
        yield mock_a


@pytest.mark.parametrize(
    ("argv", "expected_use_cache"),
    [
        (["fleet", "status"], True),
        (["fleet", "status", "--no-cache"], False),
    ],
    ids=["default-threads-use_cache-True", "no-cache-threads-use_cache-False"],
)
def test_no_cache_cli_flag_threads_use_cache_into_status(
    tmp_path: Path, argv: list[str], expected_use_cache: bool
) -> None:
    _write_fleet_registry_with_one_repo(tmp_path)
    args = build_parser().parse_args(argv)

    with _mock_fleet_status_deps() as mock_app:
        result = run_fleet_status(args)

    assert result.ok is True
    mock_app.status.assert_called_once()
    assert mock_app.status.call_args.kwargs.get("use_cache") is expected_use_cache, (
        f"argv={argv} should thread use_cache={expected_use_cache} into "
        f"OrchestratorApp.status(); got call_args={mock_app.status.call_args}"
    )


@pytest.mark.parametrize(
    ("argv", "expected_use_cache"),
    [
        (["roll-call"], True),
        (["roll-call", "--no-cache"], False),
    ],
    ids=["roll-call-default-True", "roll-call-no-cache-False"],
)
def test_roll_call_no_cache_flag_threads_use_cache(
    argv: list[str], expected_use_cache: bool
) -> None:
    from charlie_work.cli import run_command

    args = build_parser().parse_args(argv)
    mock_app = MagicMock()
    mock_app.status.return_value = MagicMock(ok=True, data={})

    run_command(mock_app, args)

    mock_app.status.assert_called_once()
    assert mock_app.status.call_args.kwargs.get("use_cache") is expected_use_cache, (
        f"argv={argv} should thread use_cache={expected_use_cache} into "
        f"OrchestratorApp.status(); got call_args={mock_app.status.call_args}"
    )


def test_fleet_status_human_readable_shows_cache_age_when_cached(
    monkeypatch, capsys, tmp_path
) -> None:
    from charlie_work import cli
    from charlie_work.command_result import CommandResult

    fake_result = CommandResult(
        True,
        "fleet status: 1 repo(s), 0 error(s), 0 stale(s)",
        {
            "repos": {
                "owner/repo": {
                    "ready_issue_count": 5,
                    "active_issue_count": 2,
                    "blocked": [],
                    "stalled": [],
                    "cache_age_seconds": 42.0,
                }
            },
            "errors": [],
            "stale": [],
            "api_worker_report": None,
        },
    )
    monkeypatch.setattr(cli, "run_fleet_status", lambda args: fake_result)

    rc = cli.main(["fleet", "status"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "(cached, 42s old)" in out, (
        f"human-readable fleet status must show cache age for cached repos; got:\n{out}"
    )


def test_fleet_status_human_readable_omits_cache_age_when_live(
    monkeypatch, capsys, tmp_path
) -> None:
    from charlie_work import cli
    from charlie_work.command_result import CommandResult

    fake_result = CommandResult(
        True,
        "fleet status: 1 repo(s), 0 error(s), 0 stale(s)",
        {
            "repos": {
                "owner/repo": {
                    "ready_issue_count": 5,
                    "active_issue_count": 2,
                    "blocked": [],
                    "stalled": [],
                    "cache_age_seconds": None,
                }
            },
            "errors": [],
            "stale": [],
            "api_worker_report": None,
        },
    )
    monkeypatch.setattr(cli, "run_fleet_status", lambda args: fake_result)

    rc = cli.main(["fleet", "status"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "cached" not in out.lower(), (
        f"human-readable fleet status must not show cache age for live repos; got:\n{out}"
    )
