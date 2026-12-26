from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from charlie_work import merge_preflight_hook as hook


def test_decide_bash_cd_resolves_correct_fleet_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    charlie_root = tmp_path / "charlie-work"
    job_cannon_root = tmp_path / "job-cannon"
    charlie_root.mkdir()
    job_cannon_root.mkdir()
    monkeypatch.setattr(
        hook,
        "_load_fleet_roots",
        lambda: {
            "senkichi/charlie-work": charlie_root,
            "senkichi/job-cannon": job_cannon_root,
        },
    )
    calls: list[Any] = []
    monkeypatch.setattr(
        hook,
        "_run_merge_check",
        lambda repo_root, pr: calls.append((repo_root, pr)) or (True, "ok"),
    )
    reason = hook._decide(
        "Bash",
        {"command": f"cd {job_cannon_root.as_posix()} && gh pr merge 1679 --squash"},
        charlie_root,
    )
    assert reason is None
    assert calls == [(job_cannon_root, 1679)]


def test_decide_bash_cd_to_non_fleet_dir_skips_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    charlie_root = tmp_path / "charlie-work"
    outside = tmp_path / "outside"
    charlie_root.mkdir()
    outside.mkdir()
    monkeypatch.setattr(hook, "_load_fleet_roots", lambda: {"senkichi/charlie-work": charlie_root})
    calls: list[Any] = []
    monkeypatch.setattr(
        hook,
        "_run_merge_check",
        lambda repo_root, pr: calls.append((repo_root, pr)) or (True, "ok"),
    )
    reason = hook._decide(
        "Bash",
        {"command": f"cd {outside.as_posix()} && gh pr merge 5 --squash"},
        charlie_root,
    )
    assert reason is None
    assert calls == []


def test_decide_bash_no_cd_warns_on_hook_cwd_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(hook, "_load_fleet_roots", lambda: {"o/repo": root})
    monkeypatch.setattr(hook, "_run_merge_check", lambda repo_root, pr: (True, "ok"))
    reason = hook._decide("Bash", {"command": "gh pr merge 5 --squash"}, root)
    assert reason is None
    stderr = capsys.readouterr().err
    assert "inferring repo from hook cwd" in stderr


def test_decide_bash_cd_does_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(hook, "_load_fleet_roots", lambda: {"o/repo": root})
    monkeypatch.setattr(hook, "_run_merge_check", lambda repo_root, pr: (True, "ok"))
    reason = hook._decide(
        "Bash", {"command": f"cd {root.as_posix()} && gh pr merge 5 --squash"}, tmp_path
    )
    assert reason is None
    stderr = capsys.readouterr().err
    assert "inferring repo from hook cwd" not in stderr


def test_decide_bash_explicit_repo_does_not_warn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(hook, "_load_fleet_roots", lambda: {"o/repo": root})
    monkeypatch.setattr(hook, "_run_merge_check", lambda repo_root, pr: (True, "ok"))
    reason = hook._decide("Bash", {"command": "gh pr merge -R o/repo 5 --squash"}, tmp_path)
    assert reason is None
    stderr = capsys.readouterr().err
    assert "inferring repo from hook cwd" not in stderr


def test_decide_bash_cd_denied_on_failed_merge_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_cannon_root = tmp_path / "job-cannon"
    charlie_root = tmp_path / "charlie-work"
    job_cannon_root.mkdir()
    charlie_root.mkdir()
    monkeypatch.setattr(
        hook,
        "_load_fleet_roots",
        lambda: {
            "senkichi/charlie-work": charlie_root,
            "senkichi/job-cannon": job_cannon_root,
        },
    )
    monkeypatch.setattr(hook, "_run_merge_check", lambda repo_root, pr: (False, "not_approved"))
    reason = hook._decide(
        "Bash",
        {"command": f"cd {job_cannon_root.as_posix()} && gh pr merge 1679 --squash"},
        charlie_root,
    )
    assert reason is not None
    assert "not_approved" in reason
    assert "#1679" in reason
    assert "senkichi/job-cannon" in reason


def test_decide_bash_cd_piped_does_not_check_wrong_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    charlie_root = tmp_path / "charlie-work"
    job_cannon_root = tmp_path / "job-cannon"
    charlie_root.mkdir()
    job_cannon_root.mkdir()
    monkeypatch.setattr(
        hook,
        "_load_fleet_roots",
        lambda: {
            "senkichi/charlie-work": charlie_root,
            "senkichi/job-cannon": job_cannon_root,
        },
    )
    calls: list[Any] = []
    monkeypatch.setattr(
        hook,
        "_run_merge_check",
        lambda repo_root, pr: calls.append((repo_root, pr)) or (True, "ok"),
    )
    reason = hook._decide(
        "Bash",
        {"command": f"echo x | cd {job_cannon_root.as_posix()} && gh pr merge 1679 --squash"},
        charlie_root,
    )
    assert reason is None
    assert calls == [(charlie_root, 1679)], (
        f"merge-check must run against charlie-work (hook cwd), not job-cannon "
        f"(piped cd); got {calls}"
    )


def test_decide_bash_cd_backgrounded_does_not_check_wrong_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    charlie_root = tmp_path / "charlie-work"
    job_cannon_root = tmp_path / "job-cannon"
    charlie_root.mkdir()
    job_cannon_root.mkdir()
    monkeypatch.setattr(
        hook,
        "_load_fleet_roots",
        lambda: {
            "senkichi/charlie-work": charlie_root,
            "senkichi/job-cannon": job_cannon_root,
        },
    )
    calls: list[Any] = []
    monkeypatch.setattr(
        hook,
        "_run_merge_check",
        lambda repo_root, pr: calls.append((repo_root, pr)) or (True, "ok"),
    )
    reason = hook._decide(
        "Bash",
        {"command": f"cd {job_cannon_root.as_posix()} & gh pr merge 1679 --squash"},
        charlie_root,
    )
    assert reason is None
    assert calls == [(charlie_root, 1679)], (
        f"merge-check must run against charlie-work (hook cwd), not job-cannon "
        f"(backgrounded cd); got {calls}"
    )
