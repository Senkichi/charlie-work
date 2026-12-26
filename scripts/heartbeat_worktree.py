from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from heartbeat_check import RepoInfo

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

GH_TIMEOUT_SECONDS = 30


def load_orchestrator_config(config_path: Path) -> tuple[dict[str, Any], str | None]:
    if config_path == Path(""):
        return {}, None
    try:
        if not config_path.exists():
            return {}, None
        raw = config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {}, f"{config_path}: {exc}"
    try:
        data = yaml.safe_load(raw) or {}
    except yaml.YAMLError as exc:
        return {}, f"{config_path}: invalid YAML: {exc}"
    if not isinstance(data, dict):
        return {}, f"{config_path}: expected a mapping at top level, got {type(data).__name__}"
    return data, None


def _slugify_branch(branch: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", branch).strip("-")
    slug = re.sub(r"-+", "-", slug)
    return slug[:80].rstrip("-") or "worktree"


def _resolved_worktrees_dir(repo: RepoInfo) -> Path:
    default = repo.state_dir / "worktrees"
    config, _error = load_orchestrator_config(repo.config_path)
    raw = config.get("claude_code", {}).get("worktrees_dir")
    if not raw or not isinstance(raw, str):
        return default
    candidate = Path(raw)
    return candidate if candidate.is_absolute() else repo.repo_root / candidate


def _registered_worktree_for_branch(repo: RepoInfo, branch: str) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=str(repo.repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    wt_path: str | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            wt_path = line[len("worktree ") :]
        elif line.startswith("branch "):
            if wt_path and line[len("branch ") :].removeprefix("refs/heads/") == branch:
                return Path(wt_path)
    return None


def _worktree_path_for_branch(
    repo: RepoInfo, branch: str, worktrees_dir: Path | None = None
) -> Path:
    registered = _registered_worktree_for_branch(repo, branch)
    if registered is not None:
        return registered
    root = worktrees_dir if worktrees_dir is not None else _resolved_worktrees_dir(repo)
    return root / _slugify_branch(branch)
