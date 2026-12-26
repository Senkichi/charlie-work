from __future__ import annotations

import subprocess
from pathlib import Path
from unittest import mock

import pytest

import _git_templates
from _worktree_fixtures import _init_repo as _init_repo_templated
from charlie_work.attempt_refs import (
    ATTEMPT_REF_PREFIX,
    AttemptSnapshot,
    list_attempt_refs,
    snapshot_attempt_ref,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _init_repo(repo_root: Path) -> None:
    _init_repo_templated(repo_root)


@pytest.fixture(scope="module", autouse=True)
def _warm_plain_git_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    if not _git_templates.reuse_enabled():
        return None
    with pytest.MonkeyPatch.context() as mp:
        for key, value in _git_templates.GIT_CONFIG_ENV.items():
            mp.setenv(key, value)
        _init_repo(tmp_path_factory.mktemp("plain-template-warmup") / "repo")
        if _git_templates._REGISTRY.lookup("plain") is None:
            return None
        return _git_templates.env_fingerprint()


def test_init_repo_goes_through_the_git_template(tmp_path: Path) -> None:
    from _worktree_fixtures import _git as wt_git

    before = _git_templates._REGISTRY.materialized["plain"]
    repo = tmp_path / "repo"
    _init_repo(repo)
    assert _git_templates._REGISTRY.materialized["plain"] == before + 1
    assert wt_git(repo, "rev-parse", "--verify", "main").stdout.strip()


@pytest.mark.skipif(
    not _git_templates.reuse_enabled(),
    reason="CI_FLEET_TEST_REUSE=off forces the fresh path; there is no template to pin",
)
def test_plain_git_template_warmed_by_module_setup(
    _warm_plain_git_template: _git_templates.EnvKey | None, tmp_path: Path
) -> None:
    warmed_env = _warm_plain_git_template
    assert warmed_env is not None, (
        "module setup did not leave a plain template registered (warm-up missing "
        "or its build fell back to the fresh path)"
    )
    call_env = _git_templates.env_fingerprint()
    assert warmed_env == call_env, (
        "module warm-up ran under a different env fingerprint than the call "
        "phase; its template can never be looked up"
    )
    registry = _git_templates._REGISTRY
    keys_before = set(registry._templates)
    copies_before = registry.materialized["plain"]

    with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
        _init_repo(tmp_path / "probe")

    assert popen.call_count == 0, (
        "the call phase spawned a process instead of copying the template"
    )
    assert registry.materialized["plain"] == copies_before + 1
    assert set(registry._templates) == keys_before, (
        "the call phase built a new plain template instead of copying the warmed one"
    )


def _commit(repo_root: Path, name: str, content: str) -> str:
    (repo_root / name).write_text(content, encoding="utf-8")
    _git(repo_root, "add", name)
    _git(repo_root, "commit", "-m", f"add {name}")
    return _git(repo_root, "rev-parse", "HEAD").stdout.strip()


def _seed_branch_commit(repo_root: Path, branch: str, name: str, content: str) -> str:
    marks_path = repo_root.parent / f"{repo_root.name}.marks"
    subprocess.run(
        ["git", "fast-import", "--quiet", f"--export-marks={marks_path}"],
        cwd=repo_root,
        input=(
            f"commit refs/heads/{branch}\n"
            "mark :1\n"
            "committer Test User <test@example.test> 0 +0000\n"
            "data <<MSG\n"
            f"add {name}\n"
            "MSG\n"
            "from refs/heads/main\n"
            f"M 100644 inline {name}\n"
            "data <<EOT\n"
            f"{content}"
            "EOT\n"
        ).encode(),
        check=True,
        capture_output=True,
    )
    return marks_path.read_text(encoding="utf-8").split()[1]


def _cat_file_batch(repo_root: Path, *specs: str) -> dict[str, tuple[str, str, bytes]]:
    proc = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=repo_root,
        input=("\n".join(specs) + "\n").encode(),
        check=True,
        capture_output=True,
    )
    output = proc.stdout
    objects: dict[str, tuple[str, str, bytes]] = {}
    pos = 0
    for spec in specs:
        header_end = output.index(b"\n", pos)
        header = output[pos:header_end].decode("ascii")
        fields = header.split()
        assert len(fields) == 3, f"unexpected cat-file header for {spec}: {header}"
        sha, kind, size_text = fields
        start = header_end + 1
        end = start + int(size_text)
        assert output[end : end + 1] == b"\n", f"unterminated cat-file object for {spec}"
        objects[spec] = (sha, kind, output[start:end])
        pos = end + 1
    assert pos == len(output), "trailing bytes after the final cat-file object"
    return objects


def _checkout_state(repo_root: Path) -> tuple[bytes, bytes, dict[str, bytes]]:
    worktree_files = {
        path.relative_to(repo_root).as_posix(): path.read_bytes()
        for root in repo_root.iterdir()
        if root.name != ".git"
        for path in (root.rglob("*") if root.is_dir() else (root,))
        if path.is_file()
    }
    return (
        (repo_root / ".git" / "HEAD").read_bytes(),
        (repo_root / ".git" / "index").read_bytes(),
        worktree_files,
    )


def test_seed_branch_commit_is_one_spawn_one_commit_ahead_of_main(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    checkout_before = _checkout_state(repo_root)

    with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
        tip = _seed_branch_commit(repo_root, "agent/issue-1", "work.txt", "some work\n")

    assert popen.call_count == 1

    objects = _cat_file_batch(repo_root, "main", "agent/issue-1", "agent/issue-1:work.txt")
    main_sha, main_kind, _main_commit = objects["main"]
    branch_sha, branch_kind, commit_bytes = objects["agent/issue-1"]
    _blob_sha, blob_kind, blob_bytes = objects["agent/issue-1:work.txt"]
    assert main_kind == "commit"
    assert branch_kind == "commit"
    assert blob_kind == "blob"
    assert branch_sha == tip
    parents = [
        line.removeprefix(b"parent ").decode("ascii")
        for line in commit_bytes.splitlines()
        if line.startswith(b"parent ")
    ]
    assert parents == [main_sha]
    assert blob_bytes == b"some work\n"

    head, index, worktree_files = _checkout_state(repo_root)
    assert head == b"ref: refs/heads/main\n"
    assert (head, index, worktree_files) == checkout_before


def test_snapshot_attempt_ref_preserves_tip(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    tip = _seed_branch_commit(repo_root, "agent/issue-1", "work.txt", "some work\n")

    snapshot = snapshot_attempt_ref(repo_root, "agent/issue-1", issue_number=1, base_ref="main")

    assert snapshot.error is None
    assert snapshot.old_tip == tip
    assert snapshot.ref_name == f"{ATTEMPT_REF_PREFIX}/issue-1/attempt-1"
    assert snapshot.ahead_of_main_count == 1

    resolved = _git(repo_root, "rev-parse", snapshot.ref_name).stdout.strip()
    assert resolved == tip


def test_snapshot_attempt_ref_no_commits_returns_all_none(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    snapshot = snapshot_attempt_ref(repo_root, "does-not-exist", issue_number=1, base_ref="main")

    assert snapshot.ref_name is None
    assert snapshot.old_tip is None
    assert snapshot.ahead_of_main_count is None
    assert snapshot.error is None


def test_snapshot_attempt_number_increments_across_calls(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    _git(repo_root, "checkout", "-b", "agent/issue-7")
    tip1 = _commit(repo_root, "attempt1.txt", "attempt 1\n")

    first = snapshot_attempt_ref(repo_root, "agent/issue-7", issue_number=7, base_ref="main")
    assert first.ref_name == f"{ATTEMPT_REF_PREFIX}/issue-7/attempt-1"
    assert first.old_tip == tip1

    tip2 = _commit(repo_root, "attempt2.txt", "attempt 2\n")
    second = snapshot_attempt_ref(repo_root, "agent/issue-7", issue_number=7, base_ref="main")
    assert second.ref_name == f"{ATTEMPT_REF_PREFIX}/issue-7/attempt-2"
    assert second.old_tip == tip2
    assert second.old_tip != first.old_tip

    refs = list_attempt_refs(repo_root, 7)
    assert refs == (
        f"{ATTEMPT_REF_PREFIX}/issue-7/attempt-1",
        f"{ATTEMPT_REF_PREFIX}/issue-7/attempt-2",
    )


def test_list_attempt_refs_empty_when_none_exist(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    assert list_attempt_refs(repo_root, 999) == ()


def test_snapshot_attempt_ref_never_raises_on_non_git_directory(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()

    snapshot = snapshot_attempt_ref(not_a_repo, "some-branch", issue_number=1, base_ref="main")

    assert isinstance(snapshot, AttemptSnapshot)
    assert snapshot.ref_name is None
    assert snapshot.old_tip is None


def test_list_attempt_refs_never_raises_on_non_git_directory(tmp_path: Path) -> None:
    not_a_repo = tmp_path / "not-a-repo"
    not_a_repo.mkdir()

    assert list_attempt_refs(not_a_repo, 1) == ()
