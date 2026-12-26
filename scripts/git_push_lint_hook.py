#!/usr/bin/env python3

from __future__ import annotations

import importlib.util
import json
import re
import shlex
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

_SHELL_SEPARATORS = frozenset({";", "|", "&", "&&", "||", "\n"})

_GIT_GLOBAL_VALUE_FLAGS = frozenset({"C", "c", "git-dir", "work-tree", "namespace", "exec-path"})

_GIT_PUSH_RE = re.compile(r"\bgit(?:\s+-\S+)*\s+push\b")

_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _load_stop_gate() -> ModuleType:
    module_name = "_worker_stop_gate_for_push_hook"
    script_dir = Path(__file__).resolve().parent
    spec = importlib.util.spec_from_file_location(module_name, script_dir / "worker_stop_gate.py")
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load worker_stop_gate.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


def _is_git_binary(tok: str) -> bool:
    base = tok.replace("\\", "/").rsplit("/", 1)[-1]
    return base in ("git", "git.exe")


def _is_command_position(tokens: list[str], idx: int) -> bool:
    if idx == 0:
        return True
    prev = tokens[idx - 1]
    if prev in _SHELL_SEPARATORS:
        return True
    if prev == "env":
        return True
    if _ENV_ASSIGNMENT_RE.match(prev):
        return True
    return False


def _is_git_push(command: str) -> bool:
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return bool(_GIT_PUSH_RE.search(command))

    idx = 0
    while idx < len(tokens):
        if not _is_git_binary(tokens[idx]) or not _is_command_position(tokens, idx):
            idx += 1
            continue
        i = idx + 1
        while i < len(tokens):
            tok = tokens[i]
            if tok in _SHELL_SEPARATORS:
                break
            if tok.startswith("--") and "=" in tok:
                i += 1
                continue
            if tok.startswith("-"):
                flag_name = tok.lstrip("-")
                if flag_name in _GIT_GLOBAL_VALUE_FLAGS and i + 1 < len(tokens):
                    i += 2
                    continue
                i += 1
                continue
            if tok == "push":
                return True
            break
        idx = i + 1 if i < len(tokens) else i
    return False


def _deny(reason: str) -> None:
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
    )


def _leading_cd_target(command: str) -> Path | None:
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return None

    target: Path | None = None
    idx = 0
    while idx < len(tokens):
        if tokens[idx] != "cd":
            break
        if idx + 2 >= len(tokens):
            return None
        path_tok = tokens[idx + 1]
        sep = tokens[idx + 2]
        if sep not in _SHELL_SEPARATORS:
            return None
        if not path_tok or path_tok.startswith("-"):
            return None
        target = Path(path_tok)
        idx += 3
    return target


def _resolve_cwd(payload: dict[str, Any], command: str = "") -> Path:
    cd_target = _leading_cd_target(command) if command else None
    if cd_target is not None and cd_target.is_absolute():
        return cd_target
    cwd_value = payload.get("cwd")
    if isinstance(cwd_value, str) and cwd_value:
        return Path(cwd_value)
    return Path.cwd()


def _check_push_lint(command: str, cwd: Path) -> str | None:
    stop_gate = _load_stop_gate()
    repo_root = stop_gate._repo_root(cwd)
    changed = stop_gate._all_changed_files(repo_root)
    if not changed:
        return None
    py_files = stop_gate._ruff_lint_paths(changed)
    if not py_files:
        return None
    result = stop_gate._run_ruff(repo_root, py_files)
    if result.block:
        return result.reason
    return None


def main() -> int:
    try:
        raw_stdin = sys.stdin.read()
    except OSError:
        raw_stdin = ""
    try:
        payload = json.loads(raw_stdin) if raw_stdin.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
    except json.JSONDecodeError:
        payload = {}

    tool_name = payload.get("tool_name") or ""
    if tool_name != "Bash":
        return 0

    tool_input = payload.get("tool_input") or {}
    if not isinstance(tool_input, dict):
        return 0
    command = tool_input.get("command") or ""
    if not isinstance(command, str) or not _is_git_push(command):
        return 0

    try:
        reason = _check_push_lint(command, _resolve_cwd(payload, command))
    except Exception as exc:  # noqa: BLE001 -- fail closed on any error during a push
        _deny(
            f"git push lint hook errored ({type(exc).__name__}: {exc}); "
            "failing closed -- fix the hook or push manually after verifying lint."
        )
        return 0
    if reason is not None:
        _deny(reason)
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised via the hook subprocess
    sys.exit(main())
