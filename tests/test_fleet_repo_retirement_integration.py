"""End-to-end retirement tests (issue #2754): real wind-down and a full pass.

The unit tests pin each skip independently; these drive a real
``OrchestratorApp`` over a real (no-remote) local-issues repo so the
wind-down contract is proven by the reaper's own side effects -- the dead
worker's sidecar disappears because it was reaped, not because a test
unlinked it -- and a retired but worker-eligible repo cannot launch
anything through ``fleet_loop``.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml

import _git_templates
from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
)
from _local_lane_fixtures import _init_repo
from charlie_work.config import build_config_from_data
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.instrumentation import query_events
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.repo_retirement import (
    repo_live_work,
    retired_pass_disposition,
    run_wind_down,
)
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


def _now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _retirement_data(*, retired: bool = True) -> dict[str, Any]:
    return {
        "fleet": {"retired": retired},
        "local_issues": {"enabled": True, "issues_dir": "docs/issues"},
        "dispatch": {"test_command": 'python -c "pass"'},
        # A bare test environment has no real sessions.db, so the probe is
        # inconclusive; 0 reaps on the first pass instead of deferring.
        "watchdog": {"max_inconclusive_probe_deferrals": 0},
        "post_mortem": {"enabled": False},
    }


def _write_repo_config(repo: Path, *, retired: bool = True) -> Path:
    path = repo / "orchestrator.config.yaml"
    path.write_text(
        yaml.safe_dump(_retirement_data(retired=retired), sort_keys=False),
        encoding="utf-8",
    )
    return path


def _write_local_issue(
    issues_dir: Path,
    number: int,
    *,
    labels: tuple[str, ...],
    state: str = "open",
) -> Path:
    now = datetime.now(UTC)
    issues_dir.mkdir(parents=True, exist_ok=True)
    path = issues_dir / f"{number:03d}_{now:%Y-%m-%d}_retirement.md"
    path.write_text(
        "---\n"
        f'title: "Retirement issue {number}"\n'
        f"state: {state}\n"
        f"labels: [{', '.join(labels)}]\n"
        f'created: "{now:%Y-%m-%d}"\n'
        'author: "test"\n'
        "---\n"
        "Body text.\n",
        encoding="utf-8",
    )
    return path


def _app(repo: Path, issues_dir: Path, config: Any) -> OrchestratorApp:
    gh = LocalFileGitHub(repo_root=repo, issues_dir=issues_dir)
    paths = runtime_paths(repo, config.runtime.state_dir)
    return OrchestratorApp(repo, paths, config, gh)


def _seed_dispatched_issue(app: OrchestratorApp, number: int, branch: str) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state.setdefault("issues", {})[str(number)] = {
            "number": number,
            "title": f"Retirement issue {number}",
            "status": "dispatched",
            "branch_name": branch,
            "worker_pid": 99999,
            "worker_process_start_time": 1.0,
        }
        save_state(app.paths.state_file, state)


def _write_dead_session(app: OrchestratorApp, repo: Path, number: int, branch: str) -> Path:
    sessions = app._layout.sessions_dir
    sessions.mkdir(parents=True, exist_ok=True)
    log_path = sessions / f"issue-{number}.log"
    log_path.write_text("Session log\n", encoding="utf-8")
    sidecar = sessions / f"issue-{number}.json"
    sidecar.write_text(
        json.dumps(
            {
                "issue_number": number,
                "branch": branch,
                "worktree_path": str(repo / "worktrees" / f"issue-{number}"),
                "prompt_path": str(repo / "prompt.md"),
                "command": ["devin", "--prompt-file", str(repo / "prompt.md")],
                "pid": 99999,
                "started_at": _now_iso(),
                "log_path": str(log_path),
                "error": None,
            }
        ),
        encoding="utf-8",
    )
    return sidecar


@pytest.fixture(scope="module", autouse=True)
def _warm_plain_git_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    """Charge the ``plain`` git-template cold build to module setup.

    The first ``plain`` materialization in a pytest process runs the template's
    multi-spawn git build; later materializations are spawn-free copies. Under
    file-scoped xdist distribution this module's first row otherwise pays that
    shared cold-start cost in its own ``call`` phase. Module fixtures run before
    the function-scoped git isolation fixture, so apply the same ``GIT_CONFIG_*``
    values here: the registry keys templates by environment fingerprint, and a
    template built without them is never looked up during a test.
    """
    if not _git_templates.reuse_enabled():
        return None
    with pytest.MonkeyPatch.context() as mp:
        for key, value in _git_templates.GIT_CONFIG_ENV.items():
            mp.setenv(key, value)
        _init_repo(tmp_path_factory.mktemp("plain-template-warmup") / "repo")
        if _git_templates._REGISTRY.lookup("plain") is None:
            return None
        return _git_templates.env_fingerprint()


@pytest.mark.skipif(
    not _git_templates.reuse_enabled(),
    reason="CI_FLEET_TEST_REUSE=off forces the fresh path; there is no template to pin",
)
def test_plain_git_template_warmed_by_module_setup(
    _warm_plain_git_template: _git_templates.EnvKey | None,  # noqa: F811 (fixture by name)
    tmp_path: Path,
) -> None:
    """The shared ``plain`` template cold build belongs in module setup.

    Every real repo in this module materializes the ``plain`` template. If the
    first materialization in an xdist worker happens inside a test row, that
    row pays the multi-spawn template build in ``call`` even though the cost is
    shared process state. This pin requires the module warm-up to register the
    template under the same environment fingerprint the call phase uses, and
    requires a later materialization to be a spawn-free copy.
    """
    warmed_env = _warm_plain_git_template
    assert warmed_env is not None, (
        "module setup did not leave a plain template registered "
        "(warm-up missing or its build fell back to the fresh path)"
    )
    assert warmed_env == _git_templates.env_fingerprint(), (
        "module warm-up ran under a different env fingerprint than the call "
        "phase; its template can never be looked up"
    )
    registry = _git_templates._REGISTRY
    keys_before = set(registry._templates)
    copies_before = registry.materialized["plain"]

    with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
        _init_repo(tmp_path / "probe")

    assert popen.call_count == 0, "the call phase spawned instead of copying the template"
    assert registry.materialized["plain"] == copies_before + 1
    assert set(registry._templates) == keys_before, (
        "the call phase built a new plain template instead of copying the warmed one"
    )


def test_real_wind_down_reaps_a_dead_worker_and_leaves_no_live_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real reaper, real app: the sidecar is gone because it was reaped."""
    repo = tmp_path / "repo"
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    _write_repo_config(repo, retired=True)
    config = build_config_from_data(_retirement_data(retired=True))
    app = _app(repo, issues_dir, config)
    number = 1
    branch = f"agent/issue-{number}"
    _write_local_issue(issues_dir, number, labels=(config.labels.in_progress,))
    _seed_dispatched_issue(app, number, branch)
    sidecar = _write_dead_session(app, repo, number, branch)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    summary = run_wind_down(app)

    assert summary["retired"] is True
    assert summary["wind_down"] is True
    assert summary["reaped"] == 1
    assert not sidecar.exists(), "the wind-down reaper must remove the dead sidecar"
    live = repo_live_work(repo, app.config, app.paths.root)
    assert live.quiescent is True
    assert retired_pass_disposition("owner/retired", repo, app.config, app.paths.root, {}) is True


# Every OrchestratorApp entry point a launch, rework, rescue, reviewer, merge-gate
# suite or tracker commit flows through. ``monkeypatch.setattr`` is strict, so a
# rename fails this test loudly instead of silently shrinking the checked set.
_LAUNCH_ENTRY_POINTS = (
    "dispatch",
    "_dispatch_impl",
    "dispatch_rework",
    "_dispatch_rework_impl",
    "dispatch_reviews",
    "_local_lane",
    "_local_dispatch_reviewers",
    "_local_dispatch_rework",
    "_local_gate_launch",
    "_launch_local_rework",
    "_flush_pass_tracker_writes",
    "merge_ready",
    "loop",
)
# The process-launch / commit primitives underneath those entry points.
_LAUNCH_PRIMITIVES = (
    "charlie_work.workflow.launch_claude_worker",
    "charlie_work.workflow.launch_devin_session",
    "charlie_work.workflow.launch_api_worker",
    "charlie_work.adapters.dispatch_sessions",
    "charlie_work.local_suite_runner.launch_suite_gate",
    "charlie_work.orchestration.local_tracker_flush.flush_tracker_writes",
)


def test_run_wind_down_reaches_no_launch_entry_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wind-down reaps and ingests verdicts; it must never launch anything.

    Round-4 review of #2791: the full-loop test's reviewer/suite assertions were
    vacuous, so adding a launch to ``run_wind_down`` could not fail any test.
    Here every launch entry point and primitive is a tripwire. Each records the
    call *before* raising, because a broad ``except`` inside wind-down would
    swallow the raise and leave a green run. The same call also does real reap
    work, so the tripwires sit on a live path rather than an empty one.
    """
    repo = tmp_path / "repo"
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    _write_repo_config(repo, retired=True)
    config = build_config_from_data(_retirement_data(retired=True))
    app = _app(repo, issues_dir, config)
    number = 1
    branch = f"agent/issue-{number}"
    _write_local_issue(issues_dir, number, labels=(config.labels.in_progress,))
    _seed_dispatched_issue(app, number, branch)
    sidecar = _write_dead_session(app, repo, number, branch)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    reached: list[str] = []

    def _tripwire(name: str) -> Any:
        def _trip(*_args: object, **_kwargs: object) -> None:
            reached.append(name)
            raise AssertionError(f"wind-down reached launch entry point {name}")

        return _trip

    for name in _LAUNCH_ENTRY_POINTS:
        monkeypatch.setattr(OrchestratorApp, name, _tripwire(f"OrchestratorApp.{name}"))
    for target in _LAUNCH_PRIMITIVES:
        monkeypatch.setattr(target, _tripwire(target))

    summary = run_wind_down(app)

    assert reached == []
    assert summary["reaped"] == 1
    assert not sidecar.exists(), "wind-down still did its real reap work"


def _write_review_sidecar(reviews: Path, *, pr: int, pid: int) -> Path:
    """A claude-code review sidecar whose claim is well past the stale timeout."""
    reviews.mkdir(parents=True, exist_ok=True)
    log_path = reviews / f"issue-{pr}-review.claude.log"
    log_path.write_text("reviewer log\n", encoding="utf-8")
    started = (
        (datetime.now(UTC) - timedelta(hours=1))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    sidecar = reviews / f"issue-{pr}.claude.json"
    sidecar.write_text(
        json.dumps(
            {
                "issue_number": pr,
                "branch": f"agent/issue-{pr}",
                "worktree_path": str(reviews / f"issue-{pr}"),
                "prompt_path": str(reviews / f"issue-{pr}-review-prompt.md"),
                "command": ["claude", "-p"],
                "pid": pid,
                "started_at": started,
                "log_path": str(log_path),
                "error": None,
                "process_start_time": 1.0,
            }
        ),
        encoding="utf-8",
    )
    return sidecar


# The launch hooks the active positive control PROVES can fire for this fixture
# (``test_active_worker_eligible_repo_launches_work`` asserts each one). The
# retired run's ``== []`` is only able to fail for these. ``reviewers`` and
# ``suites`` are recorded below purely as hermetic stubs: this fixture has no
# review-ready branch, so they never fire even when active, and asserting
# ``== []`` for them here would be vacuous. They are covered where they can
# genuinely fail -- ``test_run_wind_down_reaches_no_launch_entry_point``.
_CONTROLLED_LAUNCH_HOOKS = ("workers", "tracker_commits")


def _run_worker_eligible_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, retired: bool
) -> dict[str, Any]:
    """Run two real ``fleet_loop`` passes over the same worker-eligible fixture.

    Issue 1 is labeled ready but has a dead dispatched worker; issue 2 is
    plainly ready. The retired run must launch nothing, the active run must
    launch at least one thing (the positive control).
    """
    repo = tmp_path / "repo"
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    config_path = _write_repo_config(repo, retired=retired)
    config = build_config_from_data(_retirement_data(retired=retired))
    _write_local_issue(issues_dir, 1, labels=(config.labels.ready,))
    _write_local_issue(issues_dir, 2, labels=(config.labels.ready,))
    app = _app(repo, issues_dir, config)
    _seed_dispatched_issue(app, 1, "agent/issue-1")
    sidecar = _write_dead_session(app, repo, 1, "agent/issue-1")

    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    state_dir = repo / ".var" / "charlie-work"
    state_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "repo_root": str(repo),
        "name_with_owner": "owner/retired" if retired else "owner/active",
        "config_path": str(config_path),
        "state_dir": str(state_dir),
        "first_seen": _now_iso(),
        "last_seen": _now_iso(),
    }
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": {entry["name_with_owner"]: entry}}),
        encoding="utf-8",
    )

    launches: dict[str, list[object]] = {
        "workers": [],
        "reviewers": [],
        "suites": [],
        "tracker_commits": [],
    }
    monkeypatch.setattr(
        "charlie_work.adapters.dispatch_sessions",
        lambda *args, **kwargs: launches["workers"].append(args) or [],
    )
    for name in ("launch_claude_worker", "launch_devin_session", "launch_api_worker"):
        monkeypatch.setattr(
            f"charlie_work.workflow.{name}",
            lambda *args, _name=name, **kwargs: launches["reviewers"].append(_name),
        )
    monkeypatch.setattr(
        "charlie_work.local_suite_runner.launch_suite_gate",
        lambda *args, **kwargs: launches["suites"].append(args),
    )
    monkeypatch.setattr(
        "charlie_work.orchestration.local_tracker_flush.flush_tracker_writes",
        lambda *args, **kwargs: launches["tracker_commits"].append(args),
    )
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._run_fleet_allocation_prologue",
        lambda *_a, **_k: [],
    )
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._run_fleet_autoscale_prologue",
        lambda *_a, **_k: [],
    )
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch._run_fleet_config_retirement_sweep",
        lambda *_a, **_k: [],
    )
    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.compute_api_worker_fleet_report",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_: False)

    first = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=None,
        limit=2,
        dry_run=False,
        work_only=False,
    )
    second = fleet_loop(
        fleet_dir_override=str(fleet_dir),
        global_config=None,
        limit=2,
        dry_run=False,
        work_only=False,
    )
    return {
        "repo": repo,
        "app": app,
        "sidecar": sidecar,
        "key": entry["name_with_owner"],
        "first": first,
        "second": second,
        "launches": launches,
    }


def test_retired_worker_eligible_repo_launches_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full pass: wind-down only, then the quiescent retired repo is skipped."""
    run = _run_worker_eligible_passes(tmp_path, monkeypatch, retired=True)
    first = run["first"]
    second = run["second"]
    launches = run["launches"]

    assert first.data["retired"] == ["owner/retired"]
    assert first.data["repos"]["owner/retired"]["wind_down"] is True
    assert not run["sidecar"].exists()
    for hook in _CONTROLLED_LAUNCH_HOOKS:
        assert launches[hook] == [], hook
    assert query_events(run["app"].paths.state_file, kind="local_lane_kill_switch_stalled") == []

    assert second.data["retired_quiescent"] == ["owner/retired"]
    assert "owner/retired" not in second.data["repos"]
    for hook in _CONTROLLED_LAUNCH_HOOKS:
        assert launches[hook] == [], hook
    assert query_events(run["app"].paths.state_file, kind="local_lane_kill_switch_stalled") == []


def test_active_worker_eligible_repo_launches_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control for the retirement test: the same fixture does launch.

    Without this, ``== []`` above could never fail for a fixture that was
    simply not dispatchable.
    """
    run = _run_worker_eligible_passes(tmp_path, monkeypatch, retired=False)
    launches = run["launches"]

    assert "owner/active" in run["first"].data["repos"]
    for hook in _CONTROLLED_LAUNCH_HOOKS:
        assert launches[hook], f"the active fixture must fire the {hook} hook"
    assert run["first"].data["retired"] == []


def test_retired_repo_reaps_dead_and_live_reviewers_then_goes_quiescent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer half of wind-down (issue #2754 rework).

    A retired repo with a live and a dead review sidecar counts both as live
    work (so it does not skip), reaps the dead one through
    ``_run_review_reap_sweeps``, stays non-quiescent while the live one is
    alive, and only skips once the last reviewer is reaped. This guards the
    "winds down forever and never skips" failure.
    """
    repo = tmp_path / "repo"
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    _write_repo_config(repo, retired=True)
    config = build_config_from_data(_retirement_data(retired=True))
    app = _app(repo, issues_dir, config)
    reviews = app._layout.reviews_dir
    live_pid = 7001
    dead_pid = 7002
    live = _write_review_sidecar(reviews, pr=7, pid=live_pid)
    dead = _write_review_sidecar(reviews, pr=8, pid=dead_pid)
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda pid, *_a: pid == live_pid)

    initial = repo_live_work(repo, app.config, app.paths.root)
    assert initial.reviewers == 2
    assert initial.quiescent is False
    assert retired_pass_disposition("owner/retired", repo, app.config, app.paths.root, {}) is False

    first = run_wind_down(app)

    assert first["review_sweep"]["stalled_reaped"] == 1
    assert not dead.exists(), "the dead reviewer's sidecar must be reaped"
    assert live.exists(), "the live reviewer must not be reaped"
    remaining = repo_live_work(repo, app.config, app.paths.root)
    assert remaining.reviewers == 1
    assert remaining.quiescent is False
    assert retired_pass_disposition("owner/retired", repo, app.config, app.paths.root, {}) is False

    # The last reviewer dies; the next wind-down reaps it and the repo is
    # quiescent, so the following pass skips it entirely.
    monkeypatch.setattr("charlie_work.worker_fate.is_alive", lambda *_a: False)
    second = run_wind_down(app)

    assert second["review_sweep"]["stalled_reaped"] == 1
    assert not live.exists()
    final = repo_live_work(repo, app.config, app.paths.root)
    assert final.quiescent is True
    assert retired_pass_disposition("owner/retired", repo, app.config, app.paths.root, {}) is True
