"""Characterize today's readings at the git probe sites the probe migration touches."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import pytest

import _git_templates
import charlie_work.local_lane as local_lane
import charlie_work.main_ci_reclaim as main_ci_reclaim
import charlie_work.main_sync_git as main_sync_git
import charlie_work.worktree as worktree
from _git_probe_faults import (
    EXIT_128,
    PROBE_ARGV_PREFIXES,
    TIMEOUT,
    fault_operation,
    matches,
)
from _worktree_fixtures import (
    _clone_repo,
    _git,
    _init_repo,
    _seed_diverged_branch,
    _wt_scratch as _register_wt_scratch,  # noqa: F401 - registers the wt_scratch fixture
)
from charlie_work.subprocess_runner import RunResult
from charlie_work.worktree import WorktreeProbeFailedError


@dataclass(frozen=True)
class _AncestrySite:
    module: ModuleType
    ask: Callable[[Path, str, str], bool]


_ANCESTRY_SITES = (
    _AncestrySite(worktree, worktree._is_ancestor),
    _AncestrySite(local_lane, local_lane.is_ancestor),
    _AncestrySite(main_sync_git, main_sync_git.is_ancestor),
    _AncestrySite(main_ci_reclaim, main_ci_reclaim._is_strict_ancestor),
)

_ANCESTRY_SITE_IDS = [
    "worktree_is_ancestor",
    "local_lane_is_ancestor",
    "main_sync_git_is_ancestor",
    "main_ci_reclaim_is_strict_ancestor",
]

_ANCESTRY_ARRANGEMENTS = [
    "base_then_tip",
    "tip_then_base",
    "unknown_object",
    "non_repository",
    "timeout",
]


@pytest.fixture(scope="module", autouse=True)
def _warm_bare_clone_git_templates(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    """Build the bare/clone template pair at module setup, not in a test row.

    The clone-backed probe arrangements materialize a bare remote and its clone.
    The first materialization in an xdist worker otherwise runs the multi-spawn
    template build inside that row's call phase. Module fixtures run before the
    function-scoped git isolation fixture, so apply its ``GIT_CONFIG_*`` values
    here; otherwise the template is keyed under an environment the call phase
    never looks up.
    """
    if not _git_templates.reuse_enabled():
        return None
    with pytest.MonkeyPatch.context() as mp:
        for key, value in _git_templates.GIT_CONFIG_ENV.items():
            mp.setenv(key, value)
        root = tmp_path_factory.mktemp("bare-clone-template-warmup")
        remote = root / "remote.git"
        _init_repo(remote, bare=True)
        _clone_repo(remote, root / "repo")
        if _git_templates._REGISTRY.lookup("bare") is None:
            return None
        if _git_templates._REGISTRY.lookup("clone-of-bare") is None:
            return None
        return _git_templates.env_fingerprint()


@pytest.mark.skipif(
    not _git_templates.reuse_enabled(),
    reason="CI_FLEET_TEST_REUSE=off forces the fresh path; there is no template to pin",
)
def test_bare_clone_templates_stay_warm_in_probe_arrangement(
    _warm_bare_clone_git_templates: _git_templates.EnvKey | None, tmp_path: Path
) -> None:
    """The probe arrangement copies the bare and clone templates instead of rebuilding them."""
    warmed_env = _warm_bare_clone_git_templates
    assert warmed_env is not None, (
        "module setup did not leave the bare/clone templates registered "
        "(warm-up missing or its build fell back to the fresh path)"
    )
    assert warmed_env == _git_templates.env_fingerprint(), (
        "module warm-up ran under a different env fingerprint than the call "
        "phase; its templates can never be looked up"
    )
    registry = _git_templates._REGISTRY
    keys_before = set(registry._templates)
    bare_before = registry.materialized["bare"]
    clone_before = registry.materialized["clone-of-bare"]

    remote = tmp_path / "remote.git"
    _init_repo(remote, bare=True)
    repo = tmp_path / "repo"
    _clone_repo(remote, repo)

    assert registry.materialized["bare"] == bare_before + 1
    assert registry.materialized["clone-of-bare"] == clone_before + 1
    assert set(registry._templates) == keys_before


def _clone_with_diverged_tip(root: Path) -> tuple[Path, str, str]:
    remote = root / "remote.git"
    _init_repo(remote, bare=True)
    repo = root / "repo"
    _clone_repo(remote, repo)
    base = _git(repo, "rev-parse", "main").stdout.strip()
    tip = _seed_diverged_branch(repo, "agent/x")
    return repo, base, tip


def _ancestry_arrangement(
    arrangement: str, repo: Path, base: str, tip: str, empty: Path
) -> tuple[Path, str, str]:
    if arrangement == "base_then_tip":
        return repo, base, tip
    if arrangement == "tip_then_base":
        return repo, tip, base
    if arrangement == "unknown_object":
        return repo, "0" * 40, tip
    if arrangement == "non_repository":
        return empty, base, tip
    return repo, base, tip


@pytest.mark.parametrize("arrangement", _ANCESTRY_ARRANGEMENTS, ids=_ANCESTRY_ARRANGEMENTS)
@pytest.mark.parametrize("site", _ANCESTRY_SITES, ids=_ANCESTRY_SITE_IDS)
def test_ancestry_helper_reading(
    site: _AncestrySite,
    arrangement: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base, tip = _clone_with_diverged_tip(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    if arrangement == "timeout":
        fault_operation(monkeypatch, site.module, "is_ancestor", TIMEOUT)
    cwd, ancestor, descendant = _ancestry_arrangement(arrangement, repo, base, tip, empty)

    reading = site.ask(cwd, ancestor, descendant)

    if arrangement == "base_then_tip":
        assert reading is True
    else:
        assert reading is False


def _probe_failure_message(call: Callable[[], object]) -> str:
    try:
        call()
    except WorktreeProbeFailedError as exc:
        return str(exc)
    raise AssertionError("expected WorktreeProbeFailedError")


@pytest.mark.parametrize("arrangement", _ANCESTRY_ARRANGEMENTS, ids=_ANCESTRY_ARRANGEMENTS)
def test_ancestry_or_raise_reading(
    arrangement: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base, tip = _clone_with_diverged_tip(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    if arrangement == "timeout":
        fault_operation(monkeypatch, worktree, "is_ancestor", TIMEOUT)
    cwd, ancestor, descendant = _ancestry_arrangement(arrangement, repo, base, tip, empty)

    if arrangement == "base_then_tip":
        assert worktree._ancestry_or_raise(cwd, ancestor, descendant) is True
        return
    if arrangement == "tip_then_base":
        assert worktree._ancestry_or_raise(cwd, ancestor, descendant) is False
        return

    message = _probe_failure_message(
        lambda: worktree._ancestry_or_raise(cwd, ancestor, descendant)
    )
    if arrangement == "unknown_object":
        assert message.startswith("git merge-base --is-ancestor ")
        assert "Not a valid commit name" in message
    elif arrangement == "non_repository":
        assert "not a git repository" in message
    else:
        assert "command timed out after 60s" in message


def _clone_with_landed_and_unlanded_branches(root: Path) -> Path:
    remote = root / "remote.git"
    _init_repo(remote, bare=True)
    repo = root / "repo"
    _clone_repo(remote, repo)
    base = _git(repo, "rev-parse", "main").stdout.strip()
    _git(repo, "branch", "agent/landed", base)
    _seed_diverged_branch(repo, "agent/x")
    return repo


@pytest.mark.parametrize(
    "arrangement",
    [
        "landed_branch",
        "unlanded_branch",
        "fetch_timeout",
        "ancestry_timeout",
        "ancestry_exit_128",
        "non_repository",
    ],
    ids=[
        "landed_branch",
        "unlanded_branch",
        "fetch_timeout",
        "ancestry_timeout",
        "ancestry_exit_128",
        "non_repository",
    ],
)
def test_salvage_reachable_from_main_reading(
    arrangement: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    branch = "agent/x" if arrangement == "unlanded_branch" else "agent/landed"
    if arrangement == "non_repository":
        cwd = tmp_path / "empty"
        cwd.mkdir()
    else:
        cwd = _clone_with_landed_and_unlanded_branches(tmp_path)
    if arrangement == "fetch_timeout":
        fault_operation(monkeypatch, worktree, "fetch_origin", TIMEOUT)
    elif arrangement == "ancestry_timeout":
        fault_operation(monkeypatch, worktree, "is_ancestor", TIMEOUT)
    elif arrangement == "ancestry_exit_128":
        fault_operation(monkeypatch, worktree, "is_ancestor", EXIT_128)

    reading = worktree.salvage_branch_reachable_from_main(cwd, branch, "origin/main")

    if arrangement == "landed_branch":
        assert reading is True
    else:
        assert reading is False


def _detached_checkout_with_branch(scratch: Path) -> tuple[Path, str, str]:
    repo = scratch / "local-repo"
    _init_repo(repo)
    base = _git(repo, "rev-parse", "main").stdout.strip()
    tip = _seed_diverged_branch(repo, "agent/y")
    _git(repo, "checkout", "--detach")
    return repo, base, tip


@pytest.mark.parametrize(
    "faulted",
    [None, TIMEOUT, EXIT_128],
    ids=["unfaulted", "is_ancestor_timeout", "is_ancestor_exit_128"],
)
def test_local_merge_fast_forward_check(
    faulted: RunResult | None,
    wt_scratch: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base, tip = _detached_checkout_with_branch(wt_scratch)
    worktrees_dir = wt_scratch / "merge-worktrees"
    worktrees_dir.mkdir()
    if faulted is not None:
        fault_operation(monkeypatch, local_lane, "rev_list_left_right_count", faulted)

    outcome = local_lane.merge_branch_into_base(
        repo,
        "main",
        "agent/y",
        worktrees_dir=worktrees_dir,
    )

    assert outcome.status == "merged"
    if faulted is None:
        assert outcome.fast_forward is True
        assert outcome.merged_sha == tip
    else:
        assert outcome.fast_forward is False
        assert outcome.detail.endswith("(--no-ff)")
        parents = _git(repo, "rev-list", "--parents", "-n1", "main").stdout.strip().split()
        assert parents[1:] == [base, tip]


def test_fault_table_prefixes() -> None:
    assert matches("merge_base", ["git", "merge-base", "--is-ancestor", "a", "b"]) is False
    assert matches("merge_base", ["git", "merge-base", "a", "b"]) is True
    assert all(prefix[0] == "git" for prefix in PROBE_ARGV_PREFIXES.values())
