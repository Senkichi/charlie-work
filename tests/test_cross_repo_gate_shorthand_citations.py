from __future__ import annotations

import subprocess
from pathlib import Path

from charlie_work.cross_repo_gate import cross_repo_gate, extract_referenced_paths


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _init_git_repo_with_logs_gitignore(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    (repo / ".gitignore").write_text("logs/\n", encoding="utf-8")
    return repo


_1953_HEAD = "logs/nightly_monitor/2026-08-26/claude_config_3aroezxr/.credentials.json"
_1953_BULLET = (
    f"- `{_1953_HEAD}`, `/.claude.json`, `/sessions/30392.json`, `/sessions/30392.<hash>.key`\n"
)

_2129_HEAD = (
    "logs/nightly_monitor/2026-08-29/checkpoint_ATS-source-URL-promotion_53992_1788003900.json"
)
_2129_BULLET = (
    f"- `{_2129_HEAD}:1`, `.../checkpoint_Company-linkage_53992_1788005215.json:1`, "
    "`.../checkpoint_health_53992_1787987768.json:1`\n"
)


def test_jc_1953_shorthand_evidence_bullet_abstains(tmp_path: Path) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")

    result = cross_repo_gate(_1953_BULLET, repo)

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.missing_paths == ()
    assert set(result.neutral_paths) == {
        _1953_HEAD,
        "/.claude.json",
        "/sessions/30392.json",
    }
    assert "abstaining" in result.reason


def test_jc_2129_ellipsis_shorthand_evidence_bullet_abstains(tmp_path: Path) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")

    result = cross_repo_gate(_2129_BULLET, repo)

    assert result.passed is True
    assert result.referenced_paths == ()
    assert result.missing_paths == ()
    assert set(result.neutral_paths) == {
        _2129_HEAD,
        ".../checkpoint_Company-linkage_53992_1788005215.json",
        ".../checkpoint_health_53992_1787987768.json",
    }
    assert "abstaining" in result.reason


def test_shorthand_items_still_extract_then_classify() -> None:
    paths = extract_referenced_paths(_1953_BULLET)
    assert "/.claude.json" in paths
    assert "/sessions/30392.json" in paths


def test_standalone_leading_slash_path_still_escalates(tmp_path: Path) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    body = "The file is at `/sessions/30392.json` on the runner."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.referenced_paths == ("/sessions/30392.json",)
    assert result.missing_paths == ("/sessions/30392.json",)
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_absolute_path_continuation_with_missing_resolved_still_escalates(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    (repo / "src").mkdir()
    body = "Fix `src/missing_a.py` and `/home/operator/other-repo/missing_b.py`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.missing_paths) == {
        "src/missing_a.py",
        "/home/operator/other-repo/missing_b.py",
    }
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_shorthand_resolving_to_existing_file_counts_as_evidence(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("# a\n", encoding="utf-8")
    (repo / "src" / "b.py").write_text("# b\n", encoding="utf-8")
    body = "The change touches `src/a.py`, `/b.py`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.referenced_paths) == {"src/a.py", "/b.py"}
    assert result.missing_paths == ()


def test_shorthand_resolving_to_missing_repo_shaped_path_still_escalates(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    (repo / "src").mkdir()
    body = "The change touches `src/missing_a.py`, `/missing_b.py`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.missing_paths) == {"src/missing_a.py", "/missing_b.py"}
    assert result.neutral_paths == ()


def test_shorthand_run_with_real_missing_path_still_escalates(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    (repo / "src").mkdir()
    body = (
        "Artifacts: `logs/nightly_monitor/run/a.json`, `/b.json`. The bug is in `src/missing.py`."
    )

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.missing_paths == ("src/missing.py",)
    assert "/b.json" in result.neutral_paths
    assert "abstaining" in result.reason


def test_newline_separated_run_also_resolves(tmp_path: Path) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    body = "- `logs/nightly_monitor/run/a.json`\n  `/b.json`\n"

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert "/b.json" in result.neutral_paths


def test_ellipsis_shorthand_standalone_is_neutral(tmp_path: Path) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    body = "The output landed at `.../checkpoint_health.json:1`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.neutral_paths == (".../checkpoint_health.json",)
    assert result.referenced_paths == ()


def test_prose_separated_slash_path_is_not_a_continuation(tmp_path: Path) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    body = "`logs/run/a.json`. Later, `/etc/x.py` was implicated."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert result.missing_paths == ("/etc/x.py",)
    assert result.neutral_paths == ("logs/run/a.json",)


def test_parent_relative_sibling_repo_run_still_escalates(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    body = "Edit `../other-repo/a.py`, `../other-repo/b.py`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.missing_paths) == {
        "../other-repo/a.py",
        "../other-repo/b.py",
    }
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_parent_relative_citations_prose_separated_still_escalate(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    body = "Edit `../other-repo/a.py`. The helper it calls lives in `../other-repo/b.py`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.missing_paths) == {
        "../other-repo/a.py",
        "../other-repo/b.py",
    }
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason


def test_parent_relative_continuation_after_repo_anchor_still_escalates(
    tmp_path: Path,
) -> None:
    repo = _init_git_repo_with_logs_gitignore(tmp_path / "repo")
    (repo / "src").mkdir()
    body = "Fix `src/missing_a.py`, `../sibling-repo/missing_b.py`."

    result = cross_repo_gate(body, repo)

    assert result.passed is True
    assert set(result.missing_paths) == {
        "src/missing_a.py",
        "../sibling-repo/missing_b.py",
    }
    assert result.neutral_paths == ()
    assert "abstaining" in result.reason
