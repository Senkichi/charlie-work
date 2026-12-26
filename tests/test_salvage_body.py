from __future__ import annotations

import subprocess
from pathlib import Path

from _helpers import _init_git_repo
from _worktree_fixtures import _clone_repo, _git

from charlie_work.janitor import _TESTS_OR_RATIONALE_RE
from charlie_work.worktree import _SALVAGE_LOG_LIMIT, summarize_branch_work

_TEST_GLOBS = ("tests/**", "test_*.py", "*_test.py", "conftest.py")


def _commit_file(repo_root: Path, path: str, content: str, message: str) -> None:
    target = repo_root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo_root, "add", path)
    _git(repo_root, "commit", "-m", message)


def _empty_commit(repo_root: Path, message: str) -> None:
    _git(repo_root, "commit", "--allow-empty", "-m", message)


def test_branch_with_commits_lists_each_commit_subject(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    _git(repo_root, "checkout", "-b", "feature")
    _commit_file(repo_root, "src/thing.py", "x = 1\n", "feat: add thing")
    _commit_file(repo_root, "src/other.py", "y = 2\n", "fix: correct other")

    summary = summarize_branch_work(repo_root, "feature", "main", test_path_globs=_TEST_GLOBS)

    assert "feat: add thing" in summary
    assert "fix: correct other" in summary


def test_summary_appended_to_boilerplate_passes_janitor_gate_with_test_file(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    _git(repo_root, "checkout", "-b", "feature")
    _commit_file(repo_root, "src/thing.py", "x = 1\n", "feat: add thing")
    _commit_file(
        repo_root,
        "tests/test_thing.py",
        "def test_thing(): pass\n",
        "test: cover thing",
    )

    summary = summarize_branch_work(repo_root, "feature", "main", test_path_globs=_TEST_GLOBS)
    assert summary

    body = f"Closes #123\n\nSalvaged by the orchestrator from a worker branch.\n\n{summary}"
    assert _TESTS_OR_RATIONALE_RE.search(body)


def test_no_commits_ahead_returns_empty_and_boilerplate_only_body_fails_gate(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    _git(repo_root, "checkout", "-b", "no-commits")

    summary = summarize_branch_work(repo_root, "no-commits", "main", test_path_globs=_TEST_GLOBS)
    assert summary == ""

    body = "Closes #123\n\nSalvaged by the orchestrator from a worker branch."
    assert not _TESTS_OR_RATIONALE_RE.search(body)


def test_nonexistent_branch_returns_empty_string(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)

    summary = summarize_branch_work(
        repo_root, "does-not-exist", "main", test_path_globs=_TEST_GLOBS
    )

    assert summary == ""


def test_invalid_ref_names_return_empty_string_without_raising(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)

    assert summarize_branch_work(repo_root, "bad..name", "main", test_path_globs=_TEST_GLOBS) == ""
    assert summarize_branch_work(repo_root, "@{", "main", test_path_globs=_TEST_GLOBS) == ""
    assert (
        summarize_branch_work(repo_root, "feature", "bad..name", test_path_globs=_TEST_GLOBS) == ""
    )


def test_log_range_uses_two_dots_not_three(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)

    _git(repo_root, "checkout", "-b", "feature")
    _commit_file(repo_root, "src/thing.py", "x = 1\n", "feat: worker's own change")

    _git(repo_root, "checkout", "main")
    _commit_file(repo_root, "src/base_only.py", "z = 3\n", "chore: base-only change")

    summary = summarize_branch_work(repo_root, "feature", "main", test_path_globs=_TEST_GLOBS)

    assert "feat: worker's own change" in summary
    assert "chore: base-only change" not in summary


def test_test_path_globs_classification(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)

    _git(repo_root, "checkout", "-b", "with-tests")
    _commit_file(
        repo_root,
        "tests/test_x.py",
        "def test_x(): pass\n",
        "test: add test_x",
    )
    with_tests_summary = summarize_branch_work(
        repo_root, "with-tests", "main", test_path_globs=_TEST_GLOBS
    )
    assert "## Tests" in with_tests_summary
    assert "tests/test_x.py" in with_tests_summary
    assert "changed no test files" not in with_tests_summary

    _git(repo_root, "checkout", "main")
    _git(repo_root, "checkout", "-b", "product-only")
    _commit_file(repo_root, "src/product.py", "p = 1\n", "feat: product only")
    product_only_summary = summarize_branch_work(
        repo_root, "product-only", "main", test_path_globs=_TEST_GLOBS
    )
    assert "changed no test files" in product_only_summary


def test_salvage_log_limit_elides_and_reports_remainder(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    _git(repo_root, "checkout", "-b", "many-commits")

    total = _SALVAGE_LOG_LIMIT + 2
    for i in range(total):
        _empty_commit(repo_root, f"chore: commit number {i}")

    summary = summarize_branch_work(repo_root, "many-commits", "main", test_path_globs=_TEST_GLOBS)
    summary_lines = set(summary.splitlines())

    for i in range(total - _SALVAGE_LOG_LIMIT, total):
        assert f"- chore: commit number {i}" in summary_lines
    for i in range(0, total - _SALVAGE_LOG_LIMIT):
        assert f"- chore: commit number {i}" not in summary_lines

    assert f"... and {total - _SALVAGE_LOG_LIMIT} more commit(s)" in summary


def test_open_salvage_pr_with_empty_base_ref_still_derives_summary(tmp_path: Path) -> None:
    from _salvage_fixtures import _SalvageTestGitHub, _salvage_labels

    from charlie_work.config import OrchestratorConfig
    from charlie_work.workflow import _open_salvage_pr

    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    _git(repo_root, "checkout", "-b", "agent/issue-999")
    _commit_file(
        repo_root, "tests/test_thing.py", "def test_x():\n    pass\n", "test: cover thing"
    )

    config = OrchestratorConfig()
    active_labels, issue_labels = _salvage_labels(config)
    gh = _SalvageTestGitHub(repo_root=repo_root)

    pr_number, error, _closing_ref = _open_salvage_pr(
        gh=gh,
        config=config,
        repo_root=repo_root,
        branch="agent/issue-999",
        base_ref="",
        issue_number=999,
        active_labels=active_labels,
        issue_labels=issue_labels,
        issue_title="Something salvaged",
        source_description="completed-but-unpublished worker worktree",
    )

    assert pr_number is not None
    assert error is None
    body = gh.prs_created[0]["body"]

    assert "test: cover thing" in body
    assert "tests/test_thing.py" in body
    assert _TESTS_OR_RATIONALE_RE.search(body) is not None


def test_remote_only_branch_still_derives_summary(tmp_path: Path) -> None:
    origin_root = tmp_path / "origin"
    _init_git_repo(origin_root)
    _git(origin_root, "checkout", "-b", "feature")
    _commit_file(origin_root, "src/thing.py", "x = 1\n", "feat: remote-only work")
    _git(origin_root, "checkout", "main")

    repo_root = tmp_path / "repo"
    _clone_repo(origin_root, repo_root)
    _git(repo_root, "fetch", "origin", "feature")

    local_probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "feature"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert local_probe.returncode != 0
    remote_probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "origin/feature"],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    assert remote_probe.returncode == 0

    summary = summarize_branch_work(repo_root, "feature", "main", test_path_globs=_TEST_GLOBS)

    assert "feat: remote-only work" in summary


def test_diff_failure_reports_absence_of_evidence_not_a_zero(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    _git(repo_root, "checkout", "--orphan", "feature")
    _commit_file(repo_root, "src/thing.py", "x = 1\n", "feat: orphan work")

    summary = summarize_branch_work(repo_root, "feature", "main", test_path_globs=_TEST_GLOBS)

    assert "feat: orphan work" in summary

    assert "changed no test files" not in summary
    assert "0 file(s)" not in summary
    assert "could not be determined" in summary
