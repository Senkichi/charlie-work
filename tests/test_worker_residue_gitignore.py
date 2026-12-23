from __future__ import annotations

import subprocess
from pathlib import Path

from charlie_work.config import WORKER_OUTCOME_FILENAME, WRITER_MARKER_FILENAME

_RESIDUE_NAMES = (WORKER_OUTCOME_FILENAME, WRITER_MARKER_FILENAME)

_PR_BODY_GLOB = "PR_BODY*.md"
_PR_BODY_SAMPLE = "PR_BODY_9999.md"
_PR_BODY_BARE_SAMPLE = "PR_BODY.md"

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=_REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout


def test_worker_residue_filenames_are_gitignored() -> None:
    gitignore = (_REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    missing = [name for name in _RESIDUE_NAMES if name not in gitignore]
    assert not missing, f"worker residue not in .gitignore: {missing}"


def test_worker_residue_filenames_are_not_tracked() -> None:
    tracked = set(_git("ls-files").splitlines())
    tracked_residue = sorted(tracked.intersection(_RESIDUE_NAMES))
    assert not tracked_residue, f"worker residue tracked as source: {tracked_residue}"


def test_worker_residue_is_ignored_by_git_check_ignore() -> None:
    result = subprocess.run(
        ["git", "check-ignore", *_RESIDUE_NAMES],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    ignored = set(result.stdout.splitlines())
    not_ignored = sorted(set(_RESIDUE_NAMES) - ignored)
    assert not not_ignored, f"git check-ignore did not match: {not_ignored}"


def test_pr_body_scratch_glob_is_gitignored() -> None:
    gitignore = (_REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert _PR_BODY_GLOB in gitignore, f"PR-body scratch glob {_PR_BODY_GLOB!r} not in .gitignore"


def test_pr_body_scratch_glob_is_ignored_by_git_check_ignore() -> None:
    result = subprocess.run(
        ["git", "check-ignore", _PR_BODY_SAMPLE],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    ignored = set(result.stdout.splitlines())
    assert _PR_BODY_SAMPLE in ignored, (
        f"git check-ignore did not match {_PR_BODY_SAMPLE!r} against {_PR_BODY_GLOB!r}"
    )


def test_no_pr_body_scratch_files_are_tracked() -> None:
    tracked = _git("ls-files").splitlines()
    tracked_pr_body = sorted(
        name for name in tracked if name.startswith("PR_BODY_") and name.endswith(".md")
    )
    assert not tracked_pr_body, f"PR-body scratch files tracked as source: {tracked_pr_body}"


def test_pr_body_bare_filename_is_gitignored() -> None:
    result = subprocess.run(
        ["git", "check-ignore", _PR_BODY_BARE_SAMPLE],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    ignored = set(result.stdout.splitlines())
    assert _PR_BODY_BARE_SAMPLE in ignored, (
        f"git check-ignore did not match {_PR_BODY_BARE_SAMPLE!r} against {_PR_BODY_GLOB!r}"
    )


def test_no_bare_pr_body_file_is_tracked() -> None:
    tracked = set(_git("ls-files").splitlines())
    assert _PR_BODY_BARE_SAMPLE not in tracked, (
        f"bare PR-body scratch file tracked as source: {_PR_BODY_BARE_SAMPLE}"
    )


_PR_BODY_VARIANT_GLOBS = (
    ("_pr_body*.md", "_pr_body.md"),
    (".pr_body*.md", ".pr_body_1418.md"),
    (".worker-pr-body*.md", ".worker-pr-body.md"),
)


def test_pr_body_variant_globs_are_gitignored() -> None:
    gitignore = (_REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    missing = [glob for glob, _ in _PR_BODY_VARIANT_GLOBS if glob not in gitignore]
    assert not missing, f"PR-body variant globs not in .gitignore: {missing}"


def test_pr_body_variant_globs_are_ignored_by_git_check_ignore() -> None:
    samples = [sample for _, sample in _PR_BODY_VARIANT_GLOBS]
    result = subprocess.run(
        ["git", "check-ignore", *samples],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    ignored = set(result.stdout.splitlines())
    not_ignored = sorted(set(samples) - ignored)
    assert not not_ignored, f"git check-ignore did not match: {not_ignored}"


def test_no_pr_body_variant_scratch_files_are_tracked() -> None:
    tracked = set(_git("ls-files").splitlines())
    samples = {sample for _, sample in _PR_BODY_VARIANT_GLOBS}
    leaked = sorted(tracked & samples)
    assert not leaked, f"PR-body variant scratch files tracked as source: {leaked}"
