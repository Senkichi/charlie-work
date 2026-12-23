from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from _git_leak_guard import scrubbed_git_env
from _worktree_fixtures import _init_repo as _init_repo_templated
import charlie_work.local_lane as local_lane
from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import query_events
from charlie_work.local_issues import LocalFileGitHub, drain_patch_equiv_satisfied
from charlie_work.paths import runtime_paths
from charlie_work.subprocess_runner import RunResult, run_captured
from charlie_work.workflow import OrchestratorApp


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = scrubbed_git_env()
    result = subprocess.run(["git", *args], cwd=repo_root, capture_output=True, text=True, env=env)
    assert result.returncode == 0, (args, result.stderr)
    return result


def _init_repo(repo_root: Path) -> None:
    _init_repo_templated(repo_root)
    _git(repo_root, "config", "core.longpaths", "true")


def test_init_repo_goes_through_the_git_template(tmp_path: Path) -> None:
    import _git_templates

    before = _git_templates._REGISTRY.materialized["plain"]
    repo = tmp_path / "repo"
    _init_repo(repo)
    assert _git_templates._REGISTRY.materialized["plain"] == before + 1
    assert _git(repo, "rev-parse", "--verify", "main").stdout.strip()


def _write_issue(issues_dir: Path, number: int, *, state: str, body: str = "Body.") -> Path:
    issues_dir.mkdir(parents=True, exist_ok=True)
    path = issues_dir / f"{number:03d}_issue.md"
    path.write_text(f"---\nstate: {state}\nlabels: []\n---\n{body}\n", encoding="utf-8")
    return path


def _commit_on_branch(repo_root: Path, branch: str, filename: str) -> None:
    _git(repo_root, "switch", "-c", branch)
    (repo_root / filename).write_text("x = 1\n", encoding="utf-8")
    _git(repo_root, "add", filename)
    _git(repo_root, "commit", "-m", "work")
    _git(repo_root, "switch", "main")


def _advance_main(repo_root: Path) -> None:
    (repo_root / "main_only.py").write_text("m = 0\n", encoding="utf-8")
    _git(repo_root, "add", "main_only.py")
    _git(repo_root, "commit", "-m", "main advances")


@pytest.fixture
def local_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    _write_issue(issues_dir, 1, state="closed", body="Add helper.")
    _write_issue(issues_dir, 2, state="open", body="Blocked by #1\n\nUse the helper.")
    return repo_root, issues_dir


def test_closed_blocker_cherry_picked_work_counts_as_landed(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _advance_main(repo_root)
    _git(repo_root, "cherry-pick", "agent/issue-1-add-helper")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == set()
    assert drain_patch_equiv_satisfied(gh) == {1: (("agent/issue-1-add-helper",), "HEAD")}


def test_closed_blocker_reapplied_diff_counts_as_landed(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _git(repo_root, "switch", "agent/issue-1-add-helper")
    (repo_root / "extra.py").write_text("y = 2\n", encoding="utf-8")
    _git(repo_root, "add", "extra.py")
    _git(repo_root, "commit", "-m", "more work")
    _git(repo_root, "switch", "main")
    _advance_main(repo_root)
    _git(repo_root, "cherry-pick", "main~1..agent/issue-1-add-helper")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == set()
    assert drain_patch_equiv_satisfied(gh) == {1: (("agent/issue-1-add-helper",), "HEAD")}


def test_closed_blocker_ancestry_merged_collects_nothing(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _git(repo_root, "merge", "--no-ff", "-m", "merge", "agent/issue-1-add-helper")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == set()
    assert drain_patch_equiv_satisfied(gh) == {}


def test_closed_blocker_partially_landed_still_blocks(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _git(repo_root, "switch", "agent/issue-1-add-helper")
    (repo_root / "unlanded.py").write_text("z = 3\n", encoding="utf-8")
    _git(repo_root, "add", "unlanded.py")
    _git(repo_root, "commit", "-m", "unlanded work")
    _git(repo_root, "switch", "main")
    _advance_main(repo_root)
    _git(repo_root, "cherry-pick", "agent/issue-1-add-helper~1")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == {1}
    assert drain_patch_equiv_satisfied(gh) == {}


def test_cherry_failure_keeps_blocker(
    local_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _advance_main(repo_root)
    _git(repo_root, "cherry-pick", "agent/issue-1-add-helper")
    real_run_captured = run_captured

    def _flaky_cherry(command: list[str] | str, **kwargs: object) -> RunResult:
        if isinstance(command, list) and command[:2] == ["git", "cherry"]:
            return RunResult(returncode=128, stdout="", stderr="simulated cherry failure")
        return real_run_captured(command, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(local_lane, "run_captured", _flaky_cherry)
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    assert gh.are_issues_open([1]) == {1}
    assert drain_patch_equiv_satisfied(gh) == {}


def test_collection_is_once_per_issue_per_instance(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _advance_main(repo_root)
    _git(repo_root, "cherry-pick", "agent/issue-1-add-helper")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)

    gh.are_issues_open([1])
    gh.are_issues_open([1])
    gh.are_issues_open([1])
    assert drain_patch_equiv_satisfied(gh) == {1: (("agent/issue-1-add-helper",), "HEAD")}
    assert drain_patch_equiv_satisfied(gh) == {}


def test_drain_is_a_no_op_on_a_backend_that_does_not_collect() -> None:
    class _RemoteLike:
        pass

    assert drain_patch_equiv_satisfied(_RemoteLike()) == {}  # type: ignore[arg-type]


def test_orchestrator_drain_emits_event_once_per_issue(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _advance_main(repo_root)
    _git(repo_root, "cherry-pick", "agent/issue-1-add-helper")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    config = OrchestratorConfig()
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    app = OrchestratorApp(repo_root, paths, config, gh)

    gh.are_issues_open([1])
    app._drain_local_blocker_patch_equiv()

    events = query_events(paths.state_file, kind="local_blocker_satisfied_by_patch_equivalence")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["issue_number"] == 1
    assert payload["branch"] == "agent/issue-1-add-helper"
    assert payload["base"] == "HEAD"

    app._drain_local_blocker_patch_equiv()
    gh2 = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    gh2.are_issues_open([1])
    assert drain_patch_equiv_satisfied(gh2) == {1: (("agent/issue-1-add-helper",), "HEAD")}
    app2 = OrchestratorApp(repo_root, paths, config, gh2)
    app2._drain_local_blocker_patch_equiv()
    assert (
        len(query_events(paths.state_file, kind="local_blocker_satisfied_by_patch_equivalence"))
        == 1
    )


def test_orchestrator_drain_emits_nothing_for_unmerged_blocker(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    config = OrchestratorConfig()
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    app = OrchestratorApp(repo_root, paths, config, gh)

    assert gh.are_issues_open([1]) == {1}
    app._drain_local_blocker_patch_equiv()

    assert (
        query_events(paths.state_file, kind="local_blocker_satisfied_by_patch_equivalence") == []
    )


def test_loop_body_pass_emits_patch_equiv_event_end_to_end(
    local_repo: tuple[Path, Path],
) -> None:
    repo_root, issues_dir = local_repo
    _commit_on_branch(repo_root, "agent/issue-1-add-helper", "helper.py")
    _advance_main(repo_root)
    _git(repo_root, "cherry-pick", "agent/issue-1-add-helper")
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    config = OrchestratorConfig()
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    app = OrchestratorApp(repo_root, paths, config, gh)

    result = app._loop_body(limit=0, merge=False, now=datetime.now(UTC))

    assert result.ok, result.message
    events = query_events(paths.state_file, kind="local_blocker_satisfied_by_patch_equivalence")
    assert [event["payload"]["issue_number"] for event in events] == [1]
