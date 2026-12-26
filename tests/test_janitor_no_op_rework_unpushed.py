from __future__ import annotations

import subprocess
from pathlib import Path

from _janitor_fixtures import _config, _green_checks, _green_pr, _init_repo

from charlie_work.janitor import _get_unpushed_commit_info, run_janitor


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_no_op_rework_unpushed_commit_enrichment(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "test.txt").write_text("initial content")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )
    initial_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    worktrees_dir = tmp_path / ".var" / "charlie-work" / "worktrees"
    worktrees_dir.mkdir(parents=True, exist_ok=True)
    worktree_path = worktrees_dir / "agent-issue-123-test"
    subprocess.run(
        ["git", "worktree", "add", "-b", "agent/issue-123-test", str(worktree_path)],
        cwd=tmp_path,
        check=True,
        capture_output=True,
    )

    (worktree_path / "unpushed.txt").write_text("unpushed work")
    subprocess.run(["git", "add", "."], cwd=worktree_path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "unpushed work"],
        cwd=worktree_path,
        check=True,
        capture_output=True,
    )

    pr = _green_pr(headRefOid=initial_sha, headRefName="agent/issue-123-test")
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": initial_sha,
    }

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=tmp_path,
        review_decision=pr_state,
    )

    assert verdict.ok is False, (
        f"Expected no-op rework to fail, but verdict.ok={verdict.ok}, failures={verdict.failures}"
    )
    assert any("no pushed commits" in f or "unpushed commit" in f for f in verdict.failures), (
        f"Expected no-op rework failure, got: {verdict.failures}"
    )


def test_get_unpushed_commit_info_excludes_base_update_merge_noise(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")

    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo,
        input=b"""\
commit refs/heads/main
mark :1
committer Test User <test@example.test> 0 +0000
data <<MSG
initial
MSG
commit refs/heads/main
mark :2
committer Test User <test@example.test> 0 +0000
data <<MSG
squash-merged PR #0
MSG
from :1
commit refs/heads/main
mark :3
committer Test User <test@example.test> 0 +0000
data <<MSG
squash-merged PR #1
MSG
from :2
commit refs/heads/agent/issue-123-test
mark :4
committer Test User <test@example.test> 0 +0000
data <<MSG
merge origin/main
MSG
from :1
merge :3
reset refs/remotes/origin/agent/issue-123-test
from :1
reset refs/remotes/origin/main
from :3
""",
        check=True,
        capture_output=True,
    )
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/agent/issue-123-test")

    result = _get_unpushed_commit_info("agent/issue-123-test", repo, base_ref="main")
    assert result is None, f"expected no unpushed-commit message, got: {result!r}"


def test_get_unpushed_commit_info_reports_genuine_unpushed_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")

    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo,
        input=b"""\
commit refs/heads/main
mark :1
committer Test User <test@example.test> 0 +0000
data <<MSG
initial
MSG
commit refs/heads/agent/issue-123-test
mark :2
committer Test User <test@example.test> 0 +0000
data <<MSG
real unpushed work
MSG
from :1
M 100644 inline worker-change.txt
data <<EOF
real unpushed work
EOF
reset refs/remotes/origin/agent/issue-123-test
from :1
reset refs/remotes/origin/main
from :1
""",
        check=True,
        capture_output=True,
    )
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/agent/issue-123-test")

    result = _get_unpushed_commit_info("agent/issue-123-test", repo, base_ref="main")
    assert result is not None
    assert "1 unpushed commit(s)" in result
    assert "git push origin agent/issue-123-test" in result


def test_no_op_rework_merge_only_ignores_unpushed_base_merge_noise(tmp_path: Path) -> None:
    remote_repo = tmp_path / "remote"
    _init_repo(remote_repo)
    (remote_repo / "test.txt").write_text("initial content")
    subprocess.run(["git", "add", "."], cwd=remote_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"], cwd=remote_repo, check=True, capture_output=True
    )
    initial_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=remote_repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    local_repo = tmp_path / "local"
    subprocess.run(
        ["git", "clone", str(remote_repo), str(local_repo)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=local_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=local_repo,
        check=True,
        capture_output=True,
    )

    subprocess.run(
        ["git", "checkout", "-b", "agent/issue-123-test"],
        cwd=local_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "push", "-u", "origin", "agent/issue-123-test"],
        cwd=local_repo,
        check=True,
        capture_output=True,
    )

    subprocess.run(["git", "checkout", "main"], cwd=remote_repo, check=True, capture_output=True)
    (remote_repo / "main-change-1.txt").write_text("main branch change 1")
    subprocess.run(["git", "add", "."], cwd=remote_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "main branch change 1"],
        cwd=remote_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "agent/issue-123-test"],
        cwd=local_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "fetch", "origin"], cwd=local_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "merge", "--no-ff", "origin/main"],
        cwd=local_repo,
        check=True,
        capture_output=True,
    )
    merge_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=local_repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "push", "origin", "agent/issue-123-test"],
        cwd=local_repo,
        check=True,
        capture_output=True,
    )

    (remote_repo / "main-change-2.txt").write_text("main branch change 2")
    subprocess.run(["git", "add", "."], cwd=remote_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "main branch change 2"],
        cwd=remote_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "fetch", "origin"], cwd=local_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "merge", "--no-ff", "origin/main"],
        cwd=local_repo,
        check=True,
        capture_output=True,
    )

    pr = _green_pr(headRefOid=merge_sha, headRefName="agent/issue-123-test")
    pr_state = {
        "decision": "request_changes",
        "reviewed_head_sha": initial_sha,
    }

    verdict = run_janitor(
        pr,
        _green_checks(),
        _config(),
        pr_state=pr_state,
        repo_root=local_repo,
        review_decision=pr_state,
    )

    assert verdict.ok is False
    assert any("only by merge commits" in f for f in verdict.failures)
    assert not any("unpushed commit(s)" in f for f in verdict.failures), (
        f"expected no false unpushed-commit claim, got: {verdict.failures}"
    )
    assert any(
        "check the branch worktree for unpushed work before re-reviewing" in f
        for f in verdict.failures
    )
