from __future__ import annotations

import difflib
import os
import re
import subprocess
import tempfile
import warnings
from collections.abc import Iterable, Sequence
from pathlib import Path

import pytest

GIT_ISOLATION_ENV_VARS = (
    "GIT_CEILING_DIRECTORIES",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
)


def _canonical(path: Path | str) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def ceiling_directories(*roots: Path | str) -> list[str]:
    entries: list[str] = []
    for root in roots:
        resolved = Path(os.path.realpath(str(root)))
        for directory in (resolved, *resolved.parents):
            spelling = str(directory)
            if spelling not in entries:
                entries.append(spelling)
    return entries


def merge_ceiling_directories(*roots: Path | str) -> str:
    entries = ceiling_directories(*roots)
    for existing in os.environ.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep):
        if existing and existing not in entries:
            entries.append(existing)
    return os.pathsep.join(entries)


def protective_git_env() -> dict[str, str]:
    return {name: os.environ[name] for name in GIT_ISOLATION_ENV_VARS if name in os.environ}


def scrubbed_git_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") or key in GIT_ISOLATION_ENV_VARS
    }


_BEHAVIOR_INJECTION_KEYS = ("init.templatedir", "core.hooksPath")


def _strip_behavior_injection_keys(path: Path) -> None:
    for key in _BEHAVIOR_INJECTION_KEYS:
        subprocess.run(
            ["git", "config", "--file", str(path), "--unset-all", key],
            capture_output=True,
        )


def _global_config_content() -> bytes:
    ambient = os.environ.get("GIT_CONFIG_GLOBAL")
    if ambient:
        source = Path(ambient)
        return source.read_bytes() if source.is_file() else b""
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    parts = [
        candidate.read_bytes()
        for candidate in (xdg / "git" / "config", Path.home() / ".gitconfig")
        if candidate.is_file()
    ]
    return b"\n".join(parts)


def _system_config_content() -> bytes:
    ambient = os.environ.get("GIT_CONFIG_SYSTEM")
    if ambient:
        source = Path(ambient)
        return source.read_bytes() if source.is_file() else b""
    result = subprocess.run(
        ["git", "config", "--system", "--list", "--show-origin"],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0 and result.stdout.startswith("file:"):
        source = Path(result.stdout.split("\t", 1)[0].removeprefix("file:"))
        if source.is_file():
            return source.read_bytes()
    return b""


def install_session_git_isolation(*, basetemp: Path | None = None) -> Path:
    global_config = _global_config_content()
    system_config = _system_config_content()
    scratch = Path(tempfile.mkdtemp(prefix="pytest-git-isolation-"))
    global_file = scratch / "global.gitconfig"
    system_file = scratch / "system.gitconfig"
    global_file.write_bytes(global_config)
    system_file.write_bytes(system_config)
    _strip_behavior_injection_keys(global_file)
    _strip_behavior_injection_keys(system_file)
    os.environ["GIT_CONFIG_GLOBAL"] = str(global_file)
    os.environ["GIT_CONFIG_SYSTEM"] = str(system_file)
    roots: list[Path | str] = [basetemp] if basetemp is not None else []
    roots.append(tempfile.gettempdir())
    os.environ["GIT_CEILING_DIRECTORIES"] = merge_ceiling_directories(*roots)
    return scratch


def enclosing_repo_config_path(cwd: Path | None = None) -> Path | None:
    command = ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]
    result = subprocess.run(command, cwd=cwd, capture_output=True, text=True)
    if result.returncode != 0:
        return None
    common_dir = result.stdout.strip()
    if not common_dir:
        return None
    return Path(os.path.realpath(common_dir)) / "config"


_CONFIG_READ_FLAGS = frozenset(
    {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}
)

_CONFIG_WRITE_FLAGS = frozenset(
    {
        "--add",
        "--append",
        "--replace-all",
        "--unset",
        "--unset-all",
        "--rename-section",
        "--remove-section",
        "--edit",
        "-e",
    }
)

_CONFIG_EXTERNAL_SCOPE_FLAGS = frozenset({"--global", "--system", "--file", "-f", "--blob"})

_CONFIG_VALUE_FLAGS = frozenset(
    {"--file", "-f", "--blob", "--type", "--value", "--default", "--comment"}
)


def _config_mutation_targets_repo(args: Sequence[str]) -> bool:
    positionals = 0
    external_scope = False
    read = False
    write = False
    i = 0
    while i < len(args):
        arg = args[i]
        key = arg.split("=", 1)[0]
        if arg.startswith("-"):
            external_scope |= key in _CONFIG_EXTERNAL_SCOPE_FLAGS
            read |= key in _CONFIG_READ_FLAGS
            write |= key in _CONFIG_WRITE_FLAGS
            if key in _CONFIG_VALUE_FLAGS and "=" not in arg:
                i += 1
        else:
            positionals += 1
        i += 1
    if external_scope:
        return False
    return write or (not read and positionals >= 2)


def _repo_anchor(cwd: Path) -> Path | None:
    top = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
    )
    if top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip())
    bare = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--is-bare-repository"],
        capture_output=True,
        text=True,
    )
    if bare.returncode == 0 and bare.stdout.strip() == "true":
        gitdir = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--absolute-git-dir"],
            capture_output=True,
            text=True,
        )
        if gitdir.returncode == 0 and gitdir.stdout.strip():
            return Path(gitdir.stdout.strip())
    return None


def assert_repo_scoped_config(cwd: Path, argv: Iterable[str]) -> None:
    args = list(argv)
    if not args or args[0] != "config" or not _config_mutation_targets_repo(args[1:]):
        return
    anchor = _repo_anchor(cwd)
    resolved_cwd = _canonical(cwd)
    if anchor is not None and _canonical(anchor) == resolved_cwd:
        return
    resolved = f"the repo rooted at {anchor}" if anchor is not None else "no repository at all"
    raise AssertionError(
        f"refusing `git {' '.join(args)}` from {cwd}: repo discovery resolves "
        f"to {resolved}, not to that directory — a repo-scoped config write "
        "here would mutate an enclosing repo's config (issue #2060)"
    )


def _render_config_diff(before: bytes | None, after: bytes | None) -> str:
    before_lines = (
        [] if before is None else before.decode("utf-8", errors="backslashreplace").splitlines()
    )
    after_lines = (
        [] if after is None else after.decode("utf-8", errors="backslashreplace").splitlines()
    )
    from_label = "before" if before is not None else "absent (file created)"
    to_label = "after" if after is not None else "absent (file deleted)"
    return "\n".join(
        difflib.unified_diff(
            before_lines, after_lines, fromfile=from_label, tofile=to_label, lineterm=""
        )
    )


_SECTION_HEADER = re.compile(rb"\s*\[")
_BRANCH_HEADER = re.compile(rb'\s*\[branch "(?:[^"\\]|\\.)*"\]\s*')
_TRACKING_KEY = re.compile(rb"\s*(?:remote|merge|vscode-merge-base|gh-merge-base)\s*=")


def _without_branch_tracking(config: bytes) -> list[bytes]:
    kept: list[bytes] = []
    branch_header: bytes | None = None
    for line in config.splitlines():
        if _SECTION_HEADER.match(line):
            branch_header = line if _BRANCH_HEADER.fullmatch(line) else None
            if branch_header is None:
                kept.append(line)
        elif branch_header is None:
            kept.append(line)
        elif not _TRACKING_KEY.match(line):
            kept.extend((branch_header, line))
    return kept


def _only_branch_tracking_changed(before: bytes | None, after: bytes | None) -> bool:
    if before is None or after is None:
        return False
    return _without_branch_tracking(before) == _without_branch_tracking(after)


def fail_on_shared_config_mutation(config_path: Path, before: bytes | None, nodeid: str) -> None:
    after = config_path.read_bytes() if config_path.is_file() else None
    if after == before:
        return
    if _only_branch_tracking_changed(before, after):
        warnings.warn(
            f"{nodeid} overlapped a branch-tracking write to {config_path} by another "
            "process (worktree add, git push -u, branch delete); ignored.\n"
            + _render_config_diff(before, after),
            stacklevel=2,
        )
        return
    pytest.fail(
        f"{nodeid} coincided with a mutation of {config_path} — the enclosing "
        "repo's shared git config (issue #2060). The guard is detect-only: "
        "the file was left exactly as the writer left it, so the diff below "
        "is the live state — check whether it is a test-side leak or an "
        "unrelated concurrent write before repairing by hand.\n"
        + _render_config_diff(before, after)
    )


__all__ = [
    "GIT_ISOLATION_ENV_VARS",
    "assert_repo_scoped_config",
    "ceiling_directories",
    "enclosing_repo_config_path",
    "fail_on_shared_config_mutation",
    "install_session_git_isolation",
    "merge_ceiling_directories",
    "protective_git_env",
    "scrubbed_git_env",
]
