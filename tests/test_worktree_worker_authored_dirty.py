from __future__ import annotations

from pathlib import Path

from _worktree_fixtures import _git, _init_repo
from charlie_work import worktree as worktree_module
from charlie_work.worktree import _worker_authored_dirty


def test_worker_authored_dirty_ignores_worker_outcome_marker(tmp_path: Path) -> None:
    from charlie_work.config import DispatchConfig, WORKER_OUTCOME_FILENAME

    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    (repo_root / WORKER_OUTCOME_FILENAME).write_text(
        '{"push_succeeded": true, "pr_created": false, "error": "gh unauthenticated"}',
        encoding="utf-8",
    )

    assert _worker_authored_dirty(repo_root, DispatchConfig().injected_paths) is False


def test_worker_authored_dirty_still_flags_work_beside_worker_outcome_marker(
    tmp_path: Path,
) -> None:
    from charlie_work.config import DispatchConfig, WORKER_OUTCOME_FILENAME

    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    (repo_root / WORKER_OUTCOME_FILENAME).write_text(
        '{"push_succeeded": true, "pr_created": false, "error": "gh unauthenticated"}',
        encoding="utf-8",
    )
    (repo_root / "worker_authored.py").write_text("# real work\n", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, DispatchConfig().injected_paths) is True


def test_worker_outcome_filename_matches_the_prompt_contract() -> None:
    from charlie_work.config import WORKER_OUTCOME_FILENAME

    prompt = (
        Path(worktree_module.__file__).parent
        / "prompts"
        / "worker_sections"
        / "push_pr_outcome.md"
    ).read_text(encoding="utf-8")

    assert WORKER_OUTCOME_FILENAME in prompt


def test_worker_outcome_filename_is_re_exported_from_worktree() -> None:
    from charlie_work.config import WORKER_OUTCOME_FILENAME as CONFIG_NAME

    assert worktree_module.WORKER_OUTCOME_FILENAME is CONFIG_NAME


def test_worker_authored_dirty_ignores_custom_override_path(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    injected = repo_root / ".devin" / "prompts" / "worker.md"
    injected.parent.mkdir(parents=True)
    injected.write_text("injected prompt", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (".devin/prompts/worker.md",)) is False


def test_worker_authored_dirty_normalizes_backslash_in_override(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    injected = repo_root / ".devin" / "prompts" / "worker.md"
    injected.parent.mkdir(parents=True)
    injected.write_text("injected prompt", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (".devin\\prompts\\worker.md",)) is False


def test_worker_authored_dirty_detects_sibling_in_collapsed_untracked_dir(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    injected = repo_root / ".custom" / "prompts" / "worker.md"
    injected.parent.mkdir(parents=True)
    injected.write_text("injected prompt", encoding="utf-8")
    sibling = repo_root / ".custom" / "worker-output.txt"
    sibling.write_text("real worker output", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (".custom/prompts/worker.md",)) is True


def test_worker_authored_dirty_untracked_dir_with_only_injected_stays_clean(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    injected = repo_root / ".devin" / "prompts" / "worker.md"
    injected.parent.mkdir(parents=True)
    injected.write_text("injected prompt", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (".devin/prompts/worker.md",)) is False


def test_worker_authored_dirty_tracked_leading_dot_path_modified_in_place(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    prompt = repo_root / ".orchestrator-prompt.md"
    prompt.write_text("original prompt", encoding="utf-8")
    _git(repo_root, "add", str(prompt))
    _git(repo_root, "commit", "-m", "track prompt")
    prompt.write_text("rewritten prompt", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (".orchestrator-prompt.md",)) is False

    other = repo_root / ".other-tracked.md"
    other.write_text("original", encoding="utf-8")
    _git(repo_root, "add", str(other))
    _git(repo_root, "commit", "-m", "track other")
    other.write_text("changed", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (".orchestrator-prompt.md",)) is True


def test_worker_authored_dirty_directory_injected_path_scoped_to_its_own_tree(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    injected = repo_root / ".devin" / "prompts" / "worker.md"
    injected.parent.mkdir(parents=True)
    injected.write_text("injected prompt", encoding="utf-8")
    sibling = repo_root / ".devin" / "worker-output.txt"
    sibling.write_text("real worker output inside the excluded tree", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (".devin",)) is False

    unrelated = repo_root / "worker-result.txt"
    unrelated.write_text("unrelated worker output", encoding="utf-8")
    assert _worker_authored_dirty(repo_root, (".devin",)) is True


def test_worker_authored_dirty_directory_prefix_does_not_collide(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    cache_dir = repo_root / ".devin-cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "marker.txt").write_text("not injected", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (".devin",)) is True


def test_worker_authored_dirty_renamed_tracked_file_not_injected(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    tracked = repo_root / "tracked.txt"
    tracked.write_text("content\n", encoding="utf-8")
    _git(repo_root, "add", "tracked.txt")
    _git(repo_root, "commit", "-m", "add tracked")
    _git(repo_root, "mv", "tracked.txt", "renamed.txt")
    (repo_root / "new-worker-file.txt").write_text("also here", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, ()) is True

    _git(repo_root, "reset", "--hard")
    (repo_root / "new-worker-file.txt").unlink(missing_ok=True)
    _git(repo_root, "mv", "tracked.txt", "prompt-renamed.md")
    assert _worker_authored_dirty(repo_root, ("prompt-renamed.md",)) is False


def test_worker_authored_dirty_excludes_materialize_dirs_surface(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    prompt = repo_root / ".devin" / "prompts" / "worker.md"
    prompt.parent.mkdir(parents=True, exist_ok=True)
    prompt.write_text("original prompt\n", encoding="utf-8")
    _git(repo_root, "add", str(prompt))
    _git(repo_root, "commit", "-m", "track prompt template")

    prompt.write_text("per-dispatch prompt\n", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (), (".devin",)) is False


def test_worker_authored_dirty_detects_changes_outside_materialize_and_injected(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)

    (repo_root / "worker-output.txt").write_text("worker result\n", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, (), (".devin",)) is True


def test_worker_authored_dirty_ignores_devin_shim_residue(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    devin = repo_root / ".devin"
    devin.mkdir(parents=True)
    (devin / "AGENTS.md").write_text("agents\n", encoding="utf-8")
    (devin / "worker.md").write_text("worker\n", encoding="utf-8")
    (devin / "orchestrator.md").write_text("orch\n", encoding="utf-8")
    (devin / "hooks.v1.json").write_text("{}", encoding="utf-8")
    hooks_dir = devin / "hooks"
    hooks_dir.mkdir(parents=True)
    (hooks_dir / "pre_tool.py").write_text("# hook\n", encoding="utf-8")
    skills_dir = devin / "skills"
    skills_dir.mkdir(parents=True)
    (skills_dir / "foo.py").write_text("# skill\n", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, ()) is False


def test_worker_authored_dirty_ignores_devin_prompts_modifications(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    prompts_dir = repo_root / ".devin" / "prompts"
    prompts_dir.mkdir(parents=True)
    for name in ("worker.md", "rework.md"):
        p = prompts_dir / name
        p.write_text("original\n", encoding="utf-8")
        _git(repo_root, "add", str(p))
    _git(repo_root, "commit", "-m", "track devin prompts")
    (prompts_dir / "worker.md").write_text("rewritten\n", encoding="utf-8")
    (prompts_dir / "rework.md").write_text("rewritten\n", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, ()) is False


def test_worker_authored_dirty_ignores_pr_body_scratch_files(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    for name in ("PR_BODY.md", "PR_BODY_42.md", ".worker-pr-body.md", "_pr_body.md"):
        (repo_root / name).write_text("# PR body draft\n", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, ()) is False


def test_worker_authored_dirty_ignores_git_worktree_dir(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    wt_dir = repo_root / ".git_worktree_dir"
    wt_dir.mkdir(parents=True)
    (wt_dir / "cache.json").write_text("{}", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, ()) is False


def test_worker_authored_dirty_ignores_charlie_writer_deletion(tmp_path: Path) -> None:
    from charlie_work.config import DispatchConfig

    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    marker = repo_root / ".charlie-writer.json"
    marker.write_text('{"pid": 1}\n', encoding="utf-8")
    _git(repo_root, "add", str(marker))
    _git(repo_root, "commit", "-m", "track writer marker")
    marker.unlink()

    assert _worker_authored_dirty(repo_root, DispatchConfig().injected_paths) is False


def test_worker_authored_dirty_still_flags_real_work_alongside_shim_dirt(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    devin = repo_root / ".devin"
    devin.mkdir(parents=True)
    (devin / "AGENTS.md").write_text("agents\n", encoding="utf-8")
    (repo_root / "PR_BODY.md").write_text("# draft\n", encoding="utf-8")
    src = repo_root / "src" / "app.py"
    src.parent.mkdir(parents=True)
    src.write_text("original\n", encoding="utf-8")
    _git(repo_root, "add", str(src))
    _git(repo_root, "commit", "-m", "add app")
    src.write_text("modified by worker\n", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, ()) is True


def test_worker_authored_dirty_devin_prefix_does_not_collide(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    cache_dir = repo_root / ".devin-cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "marker.txt").write_text("not launcher\n", encoding="utf-8")

    assert _worker_authored_dirty(repo_root, ()) is True
