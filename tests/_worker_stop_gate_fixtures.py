from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from types import ModuleType

import pytest
from _script_loader import load_script_module


_SCRIPT_PATH = Path(__file__).parent.parent / "scripts" / "worker_stop_gate.py"


def _load_module() -> ModuleType:
    return load_script_module(_SCRIPT_PATH, "worker_stop_gate_under_test")


def _run_git(args: list[str], cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _git_output(args: list[str], cwd: Path) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def _set_origin_main(root: Path, sha: str) -> None:
    _run_git(["update-ref", "refs/remotes/origin/main", sha], cwd=root)


@pytest.fixture()
def gate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    module = _load_module()
    state_dir = tmp_path / "gate-state"
    monkeypatch.setattr(module, "_state_dir", lambda: _ensure_dir(state_dir))
    return module


def _ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _run_git(["init"], cwd=root)
    _run_git(["config", "user.email", "test@example.com"], cwd=root)
    _run_git(["config", "user.name", "Test"], cwd=root)
    (root / "README.md").write_text("placeholder\n", encoding="utf-8")
    _run_git(["add", "README.md"], cwd=root)
    _run_git(["commit", "-m", "init"], cwd=root)
    return root


def _stdin(payload: dict) -> io.StringIO:
    return io.StringIO(json.dumps(payload))
