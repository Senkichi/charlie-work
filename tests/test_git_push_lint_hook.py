from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from _script_loader import load_script_module

REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT_PATH = REPO_ROOT / "scripts" / "git_push_lint_hook.py"


def _load_module() -> ModuleType:
    return load_script_module(_SCRIPT_PATH, "git_push_lint_hook_under_test")


@pytest.fixture()
def hook(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    return _load_module()


def _stdin(payload: dict[str, Any]) -> io.StringIO:
    return io.StringIO(json.dumps(payload))


def _bash_payload(command: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {"tool_name": "Bash", "tool_input": {"command": command}}
    payload.update(extra)
    return payload


def test_main_non_bash_tool_allows(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(hook.sys, "stdin", _stdin({"tool_name": "edit", "tool_input": {}}))
    rc = hook.main()
    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_main_bash_non_push_allows(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git status")))
    rc = hook.main()
    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_main_malformed_stdin_allows(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO("not json"))
    rc = hook.main()
    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_main_empty_stdin_allows(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(hook.sys, "stdin", io.StringIO(""))
    rc = hook.main()
    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_main_non_dict_tool_input_allows(
    hook: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(
        hook.sys,
        "stdin",
        _stdin({"tool_name": "Bash", "tool_input": "not a dict"}),
    )
    rc = hook.main()
    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def _fake_stop_gate(
    *,
    changed: tuple[Any, ...] = (),
    ruff_block: bool = False,
    ruff_reason: str = "",
    repo_root_path: Path | None = None,
) -> ModuleType:
    import types

    fake = types.ModuleType("fake_stop_gate")

    class _ChangedFile:
        def __init__(self, path: str, deleted: bool = False, untracked: bool = False) -> None:
            self.path = path
            self.deleted = deleted
            self.untracked = untracked

    class _GateResult:
        def __init__(self, block: bool, reason: str = "") -> None:
            self.block = block
            self.reason = reason

    fake.ChangedFile = _ChangedFile  # type: ignore[attr-defined]
    fake.GateResult = _GateResult  # type: ignore[attr-defined]

    def _repo_root(cwd: Path) -> Path:
        return repo_root_path or cwd

    def _all_changed_files(repo_root: Path) -> tuple[Any, ...]:
        return changed

    def _ruff_lint_paths(changed_files: tuple[Any, ...]) -> tuple[str, ...]:
        return tuple(
            sorted(
                cf.path
                for cf in changed_files
                if not cf.deleted
                and cf.path.endswith(".py")
                and not getattr(cf, "untracked", False)
            )
        )

    def _run_ruff(repo_root: Path, py_files: tuple[str, ...]) -> Any:
        return _GateResult(block=ruff_block, reason=ruff_reason)

    fake._repo_root = _repo_root  # type: ignore[attr-defined]
    fake._all_changed_files = _all_changed_files  # type: ignore[attr-defined]
    fake._ruff_lint_paths = _ruff_lint_paths  # type: ignore[attr-defined]
    fake._run_ruff = _run_ruff  # type: ignore[attr-defined]
    return fake


def test_main_push_no_changes_allows(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: _fake_stop_gate(changed=()))
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(tmp_path))))

    rc = hook.main()

    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_main_push_no_py_files_allows(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    fake = _fake_stop_gate(
        changed=(type("CF", (), {"path": "notes.txt", "deleted": False})(),),
    )
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(tmp_path))))

    rc = hook.main()

    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_main_push_ruff_check_failure_denies(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    fake = _fake_stop_gate(
        changed=(type("CF", (), {"path": "src/dirty.py", "deleted": False})(),),
        ruff_block=True,
        ruff_reason="ruff check failed:\nE501 line too long",
    )
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(tmp_path))))

    rc = hook.main()

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "ruff check failed" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_main_push_ruff_format_failure_denies(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    fake = _fake_stop_gate(
        changed=(type("CF", (), {"path": "src/dirty.py", "deleted": False})(),),
        ruff_block=True,
        ruff_reason="ruff format --check failed:\nwould reformat dirty.py",
    )
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(tmp_path))))

    rc = hook.main()

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "ruff format" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_main_push_ruff_passes_allows(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    fake = _fake_stop_gate(
        changed=(type("CF", (), {"path": "src/clean.py", "deleted": False})(),),
        ruff_block=False,
    )
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(tmp_path))))

    rc = hook.main()

    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_main_push_deleted_py_file_skipped_allows(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    fake = _fake_stop_gate(
        changed=(type("CF", (), {"path": "src/gone.py", "deleted": True})(),),
    )
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(tmp_path))))

    rc = hook.main()

    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_main_push_repo_root_error_fails_closed(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    def _boom():
        raise RuntimeError("git binary missing")

    monkeypatch.setattr(hook, "_load_stop_gate", _boom)
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(tmp_path))))

    rc = hook.main()

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "failing closed" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_main_push_all_changed_files_error_fails_closed(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    fake = _fake_stop_gate()

    def _boom(repo_root: Path) -> tuple[Any, ...]:
        raise RuntimeError("git status failed")

    fake._all_changed_files = _boom  # type: ignore[attr-defined]
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(tmp_path))))

    rc = hook.main()

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "failing closed" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_main_push_ruff_subprocess_error_fails_closed(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    fake = _fake_stop_gate(
        changed=(type("CF", (), {"path": "src/dirty.py", "deleted": False})(),),
    )

    def _boom(repo_root: Path, py_files: tuple[str, ...]) -> Any:
        raise RuntimeError("ruff crashed")

    fake._run_ruff = _boom  # type: ignore[attr-defined]
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(tmp_path))))

    rc = hook.main()

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "failing closed" in out["hookSpecificOutput"]["permissionDecisionReason"]


def _run_git(args: list[str], cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_main_push_detached_head_fail_open_narrows_to_working_tree(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _run_git(["init"], cwd=root)
    _run_git(["config", "user.email", "test@example.com"], cwd=root)
    _run_git(["config", "user.name", "Test"], cwd=root)
    (root / "README.md").write_text("placeholder\n", encoding="utf-8")
    _run_git(["add", "README.md"], cwd=root)
    _run_git(["commit", "-m", "init"], cwd=root)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()
    _run_git(["checkout", "--detach", head_sha], cwd=root)
    (root / "clean.py").write_text("x = 1\n", encoding="utf-8")

    real_gate = hook._load_stop_gate()
    monkeypatch.setattr(
        real_gate, "_run_ruff", lambda repo_root, py_files: real_gate.GateResult(block=False)
    )
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: real_gate)
    monkeypatch.setattr(hook.sys, "stdin", _stdin(_bash_payload("git push", cwd=str(root))))

    rc = hook.main()

    assert rc == 0
    assert capsys.readouterr().out.strip() == ""


def test_main_push_cd_prefix_scopes_lint_to_cd_target(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    other = tmp_path / "worktree"
    other.mkdir()
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()

    captured: list[Path] = []

    def _capture_repo_root(cwd: Path) -> Path:
        captured.append(cwd)
        return cwd

    fake = _fake_stop_gate(changed=())
    fake._repo_root = _capture_repo_root  # type: ignore[attr-defined]
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(
        hook.sys,
        "stdin",
        _stdin(_bash_payload(f"cd {other.as_posix()} && git push", cwd=str(payload_cwd))),
    )

    rc = hook.main()

    assert rc == 0
    assert capsys.readouterr().out.strip() == ""
    assert captured == [other], (
        f"expected _repo_root resolved from cd prefix to {other}, got {captured}"
    )


def test_main_push_no_cd_uses_payload_cwd(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()

    captured: list[Path] = []

    def _capture_repo_root(cwd: Path) -> Path:
        captured.append(cwd)
        return cwd

    fake = _fake_stop_gate(changed=())
    fake._repo_root = _capture_repo_root  # type: ignore[attr-defined]
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(
        hook.sys,
        "stdin",
        _stdin(_bash_payload("git push", cwd=str(payload_cwd))),
    )

    rc = hook.main()

    assert rc == 0
    assert captured == [payload_cwd]


def test_main_push_tilde_cd_target_falls_back_to_payload_cwd(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()

    captured: list[Path] = []

    def _capture_repo_root(cwd: Path) -> Path:
        captured.append(cwd)
        return cwd

    fake = _fake_stop_gate(changed=())
    fake._repo_root = _capture_repo_root  # type: ignore[attr-defined]
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(
        hook.sys,
        "stdin",
        _stdin(_bash_payload("cd ~/x && git push", cwd=str(payload_cwd))),
    )

    rc = hook.main()

    assert rc == 0
    assert capsys.readouterr().out.strip() == "", (
        "tilde cd target must not produce a deny -- it falls back to payload.cwd"
    )
    assert captured == [payload_cwd], (
        f"expected _repo_root resolved from payload.cwd to {payload_cwd}, got {captured}"
    )


def test_main_push_relative_cd_target_falls_back_to_payload_cwd(
    hook: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
) -> None:
    payload_cwd = tmp_path / "session-default"
    payload_cwd.mkdir()

    captured: list[Path] = []

    def _capture_repo_root(cwd: Path) -> Path:
        captured.append(cwd)
        return cwd

    fake = _fake_stop_gate(changed=())
    fake._repo_root = _capture_repo_root  # type: ignore[attr-defined]
    monkeypatch.setattr(hook, "_load_stop_gate", lambda: fake)
    monkeypatch.setattr(
        hook.sys,
        "stdin",
        _stdin(_bash_payload("cd ../other && git push", cwd=str(payload_cwd))),
    )

    rc = hook.main()

    assert rc == 0
    assert capsys.readouterr().out.strip() == ""
    assert captured == [payload_cwd]


def test_claude_settings_wires_git_push_lint_hook() -> None:
    settings_path = REPO_ROOT / ".claude" / "settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    pre_tool_use = settings["hooks"]["PreToolUse"]

    bash_entry = None
    for entry in pre_tool_use:
        if entry["matcher"] == "Bash":
            bash_entry = entry
            break
    assert bash_entry is not None, "no Bash matcher in PreToolUse hooks"

    commands = [h["command"] for h in bash_entry["hooks"]]
    push_hook_cmds = [c for c in commands if "git_push_lint_hook" in c]
    assert len(push_hook_cmds) == 1, (
        f"expected exactly one git_push_lint_hook command, got {push_hook_cmds}"
    )
    assert push_hook_cmds[0].strip().endswith("|| true"), (
        "git push lint hook must fail open on crash"
    )
    assert "scripts/git_push_lint_hook.py" in push_hook_cmds[0]
