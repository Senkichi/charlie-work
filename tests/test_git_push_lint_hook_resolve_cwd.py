from __future__ import annotations

from pathlib import Path
from types import ModuleType

import pytest
from _script_loader import load_script_module

REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = REPO_ROOT / "scripts" / "git_push_lint_hook.py"


def _load_module() -> ModuleType:
    return load_script_module(_SCRIPT_PATH, "git_push_lint_hook_under_test")


@pytest.fixture()
def hook(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return _load_module()


def test_resolve_cwd_uses_payload_cwd(hook: ModuleType, tmp_path: Path) -> None:
    result = hook._resolve_cwd({"cwd": str(tmp_path)}, "git push")
    assert result == tmp_path


def test_resolve_cwd_falls_back_to_path_cwd(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    result = hook._resolve_cwd({}, "git push")
    assert result == tmp_path


def test_resolve_cwd_ignores_non_string_cwd(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    result = hook._resolve_cwd({"cwd": 123}, "git push")
    assert result == tmp_path


def test_resolve_cwd_no_command_falls_back_to_payload_cwd(
    hook: ModuleType, tmp_path: Path
) -> None:
    result = hook._resolve_cwd({"cwd": str(tmp_path)})
    assert result == tmp_path


def test_resolve_cwd_cd_prefix_overrides_payload_cwd(hook: ModuleType, tmp_path: Path) -> None:
    other = tmp_path / "worktree"
    other.mkdir()
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()
    result = hook._resolve_cwd({"cwd": str(payload_cwd)}, f"cd {other.as_posix()} && git push")
    assert result == other


def test_resolve_cwd_cd_prefix_semicolon_separator(hook: ModuleType, tmp_path: Path) -> None:
    other = tmp_path / "worktree"
    other.mkdir()
    result = hook._resolve_cwd({}, f"cd {other.as_posix()} ; git push")
    assert result == other


def test_resolve_cwd_cd_prefix_quoted_path_with_spaces(hook: ModuleType, tmp_path: Path) -> None:
    other = tmp_path / "path with spaces"
    other.mkdir()
    result = hook._resolve_cwd({}, f'cd "{other.as_posix()}" && git push')
    assert result == other


def test_resolve_cwd_cd_chain_takes_last_target(hook: ModuleType, tmp_path: Path) -> None:
    a = tmp_path / "a"
    a.mkdir()
    b = tmp_path / "b"
    b.mkdir()
    result = hook._resolve_cwd({}, f"cd {a.as_posix()} && cd {b.as_posix()} && git push")
    assert result == b


def test_resolve_cwd_cd_dash_falls_back(hook: ModuleType, tmp_path: Path) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()
    result = hook._resolve_cwd({"cwd": str(payload_cwd)}, "cd - && git push")
    assert result == payload_cwd


def test_resolve_cwd_cd_no_path_falls_back(hook: ModuleType, tmp_path: Path) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()
    result = hook._resolve_cwd({"cwd": str(payload_cwd)}, "cd && git push")
    assert result == payload_cwd


def test_resolve_cwd_cd_without_separator_falls_back(hook: ModuleType, tmp_path: Path) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()
    result = hook._resolve_cwd({"cwd": str(payload_cwd)}, "cd /x git push")
    assert result == payload_cwd


def test_resolve_cwd_non_cd_first_token_uses_payload_cwd(hook: ModuleType, tmp_path: Path) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()
    result = hook._resolve_cwd({"cwd": str(payload_cwd)}, "git -C /x push")
    assert result == payload_cwd


def test_resolve_cwd_relative_cd_target_falls_back_to_payload_cwd(
    hook: ModuleType, tmp_path: Path
) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()
    result = hook._resolve_cwd({"cwd": str(payload_cwd)}, "cd ../other && git push")
    assert result == payload_cwd


def test_resolve_cwd_tilde_cd_target_falls_back_to_payload_cwd(
    hook: ModuleType, tmp_path: Path
) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()
    result = hook._resolve_cwd({"cwd": str(payload_cwd)}, "cd ~/x && git push")
    assert result == payload_cwd


def test_resolve_cwd_bare_tilde_cd_target_falls_back_to_payload_cwd(
    hook: ModuleType, tmp_path: Path
) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()
    result = hook._resolve_cwd({"cwd": str(payload_cwd)}, "cd ~ && git push")
    assert result == payload_cwd


@pytest.mark.parametrize(
    "command,expected",
    [
        ("cd /repo && git push", Path("/repo")),
        ("cd /repo ; git push", Path("/repo")),
        ("cd /repo & git push", Path("/repo")),
        ("cd /a && cd /b && git push", Path("/b")),
        ('cd "/path with spaces" && git push', Path("/path with spaces")),
        ("cd /repo && git push origin main", Path("/repo")),
    ],
)
def test_leading_cd_target_parses(hook: ModuleType, command: str, expected: Path) -> None:
    assert hook._leading_cd_target(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "",
        "git push",
        "git -C /repo push",
        "cd - && git push",
        "cd -P /repo && git push",
        "cd && git push",
        "cd /repo git push",
        "echo cd /repo && git push",
        'git push "unterminated',
    ],
)
def test_leading_cd_target_returns_none(hook: ModuleType, command: str) -> None:
    assert hook._leading_cd_target(command) is None
