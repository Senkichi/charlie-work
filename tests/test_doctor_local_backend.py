"""``run_doctor`` against a no-pull-requests backend (issue #1706).

A ``local_issues.enabled`` repo has no GitHub remote: ``gh auth status``,
``gh label list``, and the ``--live`` field probes are all unanswerable by
construction, so doctor must report them not-applicable rather than fail a
healthy repo. The backend discriminator is the capability probe
``local_work_park.publishes_pull_requests(gh)`` -- the same one
``dead_worker_reap`` already uses -- so the ``LocalFileGitHub`` below is a
real client, and the positive controls use ``FakeDoctorGitHub`` doubles that
keep the default ``publishes_pull_requests=True``.

Sibling doctor-test seam: fixtures come from ``tests/_doctor_fixtures.py``;
the repo is a copy of the per-process ``plain`` git template
(``_worktree_fixtures._init_repo`` -> ``tests/_git_templates.py``) rather than
a fresh ``git init`` + ``git commit`` per test -- two fewer process spawns in
every test's ``call`` phase (issue #2966, the same remedy as #2387). The small
issue-file helpers stay inlined here per this repo's convention of keeping each
new test file self-contained (see test_local_review_ready.py).
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

import _git_templates
from charlie_work.config import AutoMergeConfig, LocalIssuesConfig, OrchestratorConfig
from charlie_work.doctor import run_doctor
from charlie_work.github import GitHubRunResult
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import empty_state, save_state
from _doctor_fixtures import FakeDoctorGitHub, _config, _write_workflow
from _doctor_fixtures import _warm_plain_git_template  # noqa: F401  (module-scoped autouse)
from _worktree_fixtures import _init_repo  # one-commit ``main`` repo, NO origin remote


def _write_issue(issues_dir: Path, number: int, *, slug: str = "issue") -> Path:
    issues_dir.mkdir(parents=True, exist_ok=True)
    path = issues_dir / f"{number:03d}_{slug}.md"
    path.write_text(
        f'---\ntitle: "issue {number}"\nstate: open\nlabels: []\n---\nBody.\n',
        encoding="utf-8",
    )
    return path


def _local_config(**kwargs):
    """A config for a healthy local-file repo.

    ``auto_merge`` off is the honest setting for a no-remote repo (there is
    no merge gate to satisfy); ``review_dispatch`` stays on from ``_config``
    -- irrelevant either way once the check is capability-gated, but a real
    local config is free to leave the flag set.
    """
    kwargs.setdefault("auto_merge", AutoMergeConfig(enabled=False))
    kwargs.setdefault("local_issues", LocalIssuesConfig(enabled=True))
    return _config(**kwargs)


def _local_gh(repo_root: Path, issues_dir: Path) -> LocalFileGitHub:
    return LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)


def _by_name(checks):
    return {check.name: check for check in checks}


@pytest.mark.skipif(
    not _git_templates.reuse_enabled(),
    reason="CI_FLEET_TEST_REUSE=off forces the fresh path; there is no template to pin",
)
def test_plain_git_template_warmed_by_module_setup(
    _warm_plain_git_template: _git_templates.EnvKey | None,  # noqa: F811 (fixture by name)
    tmp_path: Path,
) -> None:
    """Issue #3018 pin: the ``plain`` template is built at module setup, under the
    fingerprint the ``call`` phase looks up, so no test here pays the cold build.

    Fails if the warm-up is missing or fell back to the fresh path (the fixture then
    returns ``None``), if it ran under a different ``GIT_CONFIG_*`` environment than
    a test does (the template could never be looked up), or if ``_init_repo`` spawns
    or builds a template anyway in the ``call`` phase.
    """
    assert _warm_plain_git_template is not None, "no plain template registered at module setup"
    assert _warm_plain_git_template == _git_templates.env_fingerprint(), (
        "module warm-up ran under a different env fingerprint than the call phase"
    )
    registry = _git_templates._REGISTRY
    keys_before = set(registry._templates)
    with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
        _init_repo(tmp_path / "probe")
    assert popen.call_count == 0, "the call phase spawned instead of copying the template"
    assert set(registry._templates) == keys_before, "the call phase built a new template"


def test_doctor_passes_on_healthy_local_file_repo(tmp_path: Path) -> None:
    """Acceptance (issue #1706): a correctly configured local repo is green.

    Every gh-shaped check reports not-applicable instead of failing, and the
    local-specific checks pass on a real LocalFileGitHub over a valid
    issues dir.
    """
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    _write_issue(issues_dir, 2, slug="second")
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert ok is True, [(c.name, c.detail) for c in checks if not c.ok and c.severity == "error"]
    # The gh-shaped checks report not-applicable rather than failing.
    assert by_name["gh on PATH"].ok is True
    assert "not applicable" in by_name["gh on PATH"].detail
    assert by_name["gh auth"].ok is True
    assert by_name["github labels"].ok is True
    assert "not applicable" in by_name["github labels"].detail
    # Issue #1853: the worker-GitHub-token check is retired — workers stay
    # credential-free by design, so no "worker GitHub token" finding exists
    # on any backend.
    assert "worker GitHub token" not in by_name
    # And the local-specific checks ran and passed.
    assert by_name["local issues dir"].ok is True
    assert "2 issue file(s)" in by_name["local issues dir"].detail
    assert by_name["local issue files"].ok is True
    assert by_name["state dir gitignored"].ok is True


def test_doctor_stock_default_config_on_local_backend(tmp_path: Path) -> None:
    """Acceptance (issue #1706): a STOCK ``OrchestratorConfig()`` stays green.

    The healthy-repo test above runs ``_local_config()``, which overrides the
    two knobs this scenario is about (``auto_merge`` off, ``review_dispatch``
    on). A real first-time local repo runs on package defaults instead:
    ``auto_merge.enabled=True`` with empty ``required_checks`` and
    ``review_dispatch.enabled=False``/``rescue.enabled=False`` — the exact
    inputs that make ``required checks configured`` and
    ``review-to-verdict path`` fail on a PR-publishing backend. On a
    ``LocalFileGitHub`` both must report not-applicable, or a healthy local
    repo on stock defaults exits non-zero — the original #1706 bug.
    """
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    # Deliberately NOT _local_config()/_config(): the dataclass defaults are
    # the scenario under test. Pin them so a default change makes this test
    # say so rather than silently covering a different config.
    config = OrchestratorConfig()
    assert config.auto_merge.enabled is True
    assert config.auto_merge.required_checks == ()
    assert config.review_dispatch.enabled is False
    assert config.rescue.enabled is False
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["required checks configured"].ok is True
    assert by_name["required checks configured"].severity == "warning"
    assert "not applicable" in by_name["required checks configured"].detail
    assert by_name["review-to-verdict path"].ok is True
    assert by_name["review-to-verdict path"].severity == "warning"
    assert "not applicable" in by_name["review-to-verdict path"].detail
    assert ok is True, [(c.name, c.detail) for c in checks if not c.ok and c.severity == "error"]


def test_doctor_gh_auth_failure_still_fails_on_publishing_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Positive control: a real-client double with failing `auth status` fails.

    Proves the local-backend skip is capability-driven, not unconditional:
    a backend that publishes PRs (the default for every double) still runs
    the gh-shaped checks and still fails on a broken `gh auth`.
    """
    _init_repo(tmp_path)

    class _AuthFailingGitHub(FakeDoctorGitHub):
        def auth_status(self) -> GitHubRunResult:
            error = "gh auth status: not logged in"
            return GitHubRunResult(
                ok=False, returncode=1, stdout="", stderr=error, value=None, error=error
            )

    # `gh` must resolve on PATH for the auth probe to run at all; fake the
    # resolution so the test does not depend on the host having gh installed.
    monkeypatch.setattr(shutil, "which", lambda name: "/fake/gh" if name == "gh" else None)
    config = _config(auto_merge=AutoMergeConfig(enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _AuthFailingGitHub(labels=config.labels.all)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["gh auth"].ok is False
    assert "not logged in" in by_name["gh auth"].detail
    assert ok is False


def test_doctor_live_skips_gh_field_probes_on_local_backend(tmp_path: Path) -> None:
    """``--live`` must not call ``gh.run`` on a backend where it raises."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        live=True,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["gh field lists"].ok is True
    assert "skipped" in by_name["gh field lists"].detail
    assert not any(name.startswith("gh field list:") for name in by_name)
    assert ok is True


def test_doctor_missing_issues_dir_is_blocking(tmp_path: Path) -> None:
    """A missing issues dir is the local backend's `gh outage`: blocking."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, tmp_path / "docs" / "issues")  # never created

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["local issues dir"].ok is False
    assert by_name["local issues dir"].severity == "error"
    assert ok is False


def test_doctor_surfaces_issue_file_scan_problems_as_warning(tmp_path: Path) -> None:
    """Bad frontmatter / duplicate numbers drop issues from dispatch silently;
    doctor surfaces them as a warning (the backend itself warns-and-continues).
    """
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    (issues_dir / "002_broken.md").write_text(
        "---\nstate: [unclosed\n---\nbody\n", encoding="utf-8"
    )
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["local issue files"].ok is False
    assert by_name["local issue files"].severity == "warning"
    assert "002_broken.md" in by_name["local issue files"].detail
    assert ok is True  # warnings do not block


def test_doctor_flags_state_dir_not_gitignored(tmp_path: Path) -> None:
    """An un-ignored state dir pollutes the consumer repo's `git status` and
    is committable by a worker `git add -A` -- a blocking finding."""
    _init_repo(tmp_path)
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["state dir gitignored"].ok is False
    assert by_name["state dir gitignored"].severity == "error"
    assert ".var" in by_name["state dir gitignored"].detail
    assert ok is False


def test_doctor_state_dir_gitignored_dir_only_pattern_missing_dir(
    tmp_path: Path,
) -> None:
    """A dir-only .gitignore pattern covers a state dir that does not exist yet.

    ``git check-ignore -q <path>`` cannot tell that a nonexistent path is a
    directory, so a dir-only pattern like ``.var/charlie-work/`` does not
    match the bare state-dir path (rc=1) even though everything under it is
    ignored. Probing the bare dir therefore reports a healthy fresh repo —
    one whose state dir has simply not been created — as a blocking failure.
    The probe must target a file inside the state dir (``paths.state_file``).
    Every other state-dir test in this module uses the parent-level ``.var/``
    pattern, which matches via the ignored parent and so masked this.
    """
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/charlie-work/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    assert not paths.root.exists()  # the fresh-repo scenario under test
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["state dir gitignored"].ok is True
    assert ok is True, [(c.name, c.detail) for c in checks if not c.ok and c.severity == "error"]


def test_doctor_state_dir_gitignored_dir_only_pattern_existing_dir(
    tmp_path: Path,
) -> None:
    """Same dir-only pattern with the state dir already created stays green.

    Positive control for the missing-dir variant: once ``.var/charlie-work/``
    exists on disk, check-ignore can classify the bare dir path too, so this
    passes under either probe — it pins the steady-state behaviour.
    """
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/charlie-work/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["state dir gitignored"].ok is True
    assert ok is True, [(c.name, c.detail) for c in checks if not c.ok and c.severity == "error"]


def test_doctor_check_name_gate_skipped_on_local_backend(tmp_path: Path) -> None:
    """required_checks + a non-matching workflow emit no `check name:` entries.

    On a PR-publishing backend this config produces a failing
    ``check name: Tests`` entry (no workflow job reports that name). On a
    no-PR backend the whole required-checks-vs-workflows gate is
    capability-gated (``publishes_prs and ...``), so nothing is emitted and
    ``required checks configured`` reports not-applicable while noting that
    the configured auto_merge settings are inert. Dropping ``publishes_prs``
    from that guard reintroduces the original #1706 false-positive failure.
    """
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    _write_workflow(
        tmp_path,
        "name: ci\n"
        "on: [push]\n"
        "jobs:\n"
        "  lint:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: ruff check .\n",
    )
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    config = _local_config(auto_merge=AutoMergeConfig(enabled=True, required_checks=("Tests",)))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert not any(name.startswith("check name:") for name in by_name)
    required = by_name["required checks configured"]
    assert required.ok is True
    assert required.severity == "warning"
    assert "not applicable" in required.detail
    assert "auto_merge settings are inert" in required.detail
    assert ok is True, [(c.name, c.detail) for c in checks if not c.ok and c.severity == "error"]


def test_doctor_state_dir_outside_repo_is_not_applicable(tmp_path: Path) -> None:
    """An absolute runtime.state_dir outside the repo has nothing to ignore."""
    _init_repo(tmp_path)
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    config = _local_config()
    outside = tmp_path.parent / "outside-state"
    paths = runtime_paths(tmp_path, str(outside))
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["state dir gitignored"].ok is True
    assert "outside the repo" in by_name["state dir gitignored"].detail
    assert ok is True


def test_doctor_local_merge_queue_checks_when_enabled(tmp_path: Path) -> None:
    """The forward-declared local_merge_queue section lights up its checks:
    main checkout on a branch, verify command binaries on PATH."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    config = _local_config()
    # The config section does not exist on OrchestratorConfig yet; inject the
    # documented shape so the getattr-guarded checks are exercised.
    object.__setattr__(
        config,
        "local_merge_queue",
        SimpleNamespace(
            enabled=True,
            verify_commands=(("definitely-not-a-real-binary-1706", "--check"),),
        ),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["local merge queue branch"].ok is True  # unborn-or-main HEAD
    verify = by_name["local merge queue verify commands"]
    assert verify.ok is False
    assert "definitely-not-a-real-binary-1706" in verify.detail
    assert ok is False


def test_doctor_local_merge_queue_detached_head_fails(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    subprocess.run(
        ["git", "checkout", "--detach", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    config = _local_config()
    object.__setattr__(
        config,
        "local_merge_queue",
        SimpleNamespace(enabled=True, verify_commands=()),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["local merge queue branch"].ok is False
    assert by_name["local merge queue verify commands"].ok is True  # empty is satisfiable
    assert ok is False


# ---------------------------------------------------------------------------
# Issue #1968: the "local lane kill switch" doctor check.
# ---------------------------------------------------------------------------


def _write_review_ready_issue(issues_dir: Path, number: int) -> Path:
    issues_dir.mkdir(parents=True, exist_ok=True)
    path = issues_dir / f"{number:03d}_issue.md"
    path.write_text(
        f'---\ntitle: "issue {number}"\nstate: open\nlabels: ["agent:review-ready"]\n---\nBody.\n',
        encoding="utf-8",
    )
    return path


def _seed_issue_age(paths, number: int, *, hours: float) -> None:
    state = empty_state()
    state["issues"][str(number)] = {
        "updated_at": (datetime.now(UTC) - timedelta(hours=hours))
        .isoformat()
        .replace("+00:00", "Z")
    }
    save_state(paths.state_file, state)


def test_doctor_warns_when_local_lane_kill_switch_strands_parked_issue(
    tmp_path: Path,
) -> None:
    """``_local_config`` carries ``auto_merge.enabled: false`` (the honest
    no-remote setting); a review-ready issue parked past
    ``local_lane.kill_switch_stall_hours`` must surface a warning-severity
    finding that names the config key to flip -- the exact silent-stranding
    gap issue #1968 exists to close."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_review_ready_issue(issues_dir, 5)
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_issue_age(paths, 5, hours=48)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    check = by_name["local lane kill switch"]
    assert check.ok is False
    assert check.severity == "warning"
    assert "auto_merge.enabled" in check.detail
    assert "5" in check.detail
    assert ok is True  # warning-severity: the config is honored as written


def test_doctor_local_lane_kill_switch_ok_when_lane_armed(tmp_path: Path) -> None:
    """Positive control: the same stale review-ready issue with both
    switches on reports armed, not stranded."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_review_ready_issue(issues_dir, 5)
    config = _local_config(auto_merge=AutoMergeConfig(enabled=True))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_issue_age(paths, 5, hours=48)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["local lane kill switch"].ok is True
    assert "armed" in by_name["local lane kill switch"].detail
    assert ok is True


def test_doctor_local_lane_kill_switch_quiet_under_threshold(tmp_path: Path) -> None:
    """A review-ready issue younger than the stall threshold is not yet a
    finding -- the switch is honored and nothing is stranded."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_review_ready_issue(issues_dir, 5)
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    _seed_issue_age(paths, 5, hours=1)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )

    by_name = _by_name(checks)
    assert by_name["local lane kill switch"].ok is True
    assert "nothing" in by_name["local lane kill switch"].detail
    assert ok is True


# ---------------------------------------------------------------------------
# Issue #2434: the "local tracker writes" check. The backend's tracker writes
# commit once per pass (orchestration.local_tracker_flush), so doctor reads
# the real working tree and escalates on repeated pass-flush deferrals.
# ---------------------------------------------------------------------------


def _committed_issues_repo(tmp_path: Path):
    """A git repo with the issues dir tracked and CLEAN (commits the files)."""
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    issues_dir = tmp_path / "docs" / "issues"
    _write_issue(issues_dir, 1)
    for argv in (
        ["git", "add", "--", "docs/issues"],
        ["git", "-c", "user.name=t", "-c", "user.email=t", "commit", "-m", "seed"],
    ):
        subprocess.run(argv, cwd=tmp_path, check=True, capture_output=True, text=True)
    return issues_dir


def _dirty_one_issue(issues_dir: Path) -> None:
    path = issues_dir / "001_issue.md"
    path.write_text(
        '---\ntitle: "issue 1"\nstate: closed\nlabels: []\n---\nBody.\n',
        encoding="utf-8",
    )


def _run_local_doctor(tmp_path: Path, paths, config, gh):
    return run_doctor(
        tmp_path,
        paths,
        config,
        tmp_path / "orchestrator.config.yaml",
        gh,
        fleet_dir_override=str(tmp_path / "fleet"),
    )


def test_doctor_tracker_writes_green_when_issues_dir_clean(tmp_path: Path) -> None:
    """A clean issues dir (every flush committed) is a green check with the
    mechanism named, so the operator can see what keeps the tree clean."""
    issues_dir = _committed_issues_repo(tmp_path)
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = _run_local_doctor(tmp_path, paths, config, gh)

    check = _by_name(checks)["local tracker writes"]
    assert check.ok is True
    assert "committed at each pass flush" in check.detail
    assert ok is True


def test_doctor_tracker_writes_notes_a_single_deferral(tmp_path: Path) -> None:
    """Dirty + one recorded deferral: not yet an accumulation warning (the
    next pass's flush sweeps it), but the note names the mechanism."""
    from charlie_work.instrumentation import log_event

    issues_dir = _committed_issues_repo(tmp_path)
    _dirty_one_issue(issues_dir)
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    log_event(
        paths.state_file,
        "local_tracker_writes_deferred",
        {"reason": "unresolved merge conflicts inside issues_dir"},
        repo=tmp_path.name,
    )
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = _run_local_doctor(tmp_path, paths, config, gh)

    check = _by_name(checks)["local tracker writes"]
    assert check.ok is True
    assert check.severity == "warning"
    assert "1 issue file(s) uncommitted" in check.detail
    assert ok is True


def test_doctor_tracker_writes_warns_after_repeated_deferrals(tmp_path: Path) -> None:
    """Dirty + two deferrals within the window: the accumulation the fix
    exists to prevent -- a warning-severity finding naming the reasons."""
    from charlie_work.instrumentation import log_event

    issues_dir = _committed_issues_repo(tmp_path)
    _dirty_one_issue(issues_dir)
    config = _local_config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    for reason in ("HEAD is detached", "MERGE_HEAD references an interrupted merge"):
        log_event(
            paths.state_file,
            "local_tracker_writes_deferred",
            {"reason": reason},
            repo=tmp_path.name,
        )
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = _run_local_doctor(tmp_path, paths, config, gh)

    check = _by_name(checks)["local tracker writes"]
    assert check.ok is False
    assert check.severity == "warning"
    assert "across more than one pass" in check.detail
    assert "HEAD is detached" in check.detail
    assert ok is True  # warning-severity


def test_doctor_tracker_writes_notes_disabled_kill_switch(tmp_path: Path) -> None:
    """``commit_writes: false``: the dirt is deliberate config -- a note, not
    an escalation, and no deferral threshold is consulted."""
    from charlie_work.config import LocalIssuesConfig

    issues_dir = _committed_issues_repo(tmp_path)
    _dirty_one_issue(issues_dir)
    config = _local_config(local_issues=LocalIssuesConfig(enabled=True, commit_writes=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = _local_gh(tmp_path, issues_dir)

    ok, checks = _run_local_doctor(tmp_path, paths, config, gh)

    check = _by_name(checks)["local tracker writes"]
    assert check.ok is True
    assert check.severity == "warning"
    assert "commit_writes" in check.detail
    assert ok is True
