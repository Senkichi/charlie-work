from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .config import OrchestratorConfig
from .paths import runtime_paths

logger = logging.getLogger(__name__)

MAX_ERROR_CHARS = 500

LAUNCH_ERR_CONFIG = "config"
LAUNCH_ERR_CREDENTIALS = "credentials"
LAUNCH_ERR_BUDGET = "budget"
LAUNCH_ERR_WORKTREE = "worktree"
LAUNCH_ERR_PROMPT = "prompt"
LAUNCH_ERR_ENV = "env"
LAUNCH_ERR_RENDER = "render"
LAUNCH_ERR_SPAWN = "spawn"
LAUNCH_ERR_EXIT = "exit"
LAUNCH_ERR_PRECHECK = "precheck"
LAUNCH_ERR_INTERNAL = "internal"

LAUNCH_ERROR_CLASSES: frozenset[str] = frozenset(
    {
        LAUNCH_ERR_CONFIG,
        LAUNCH_ERR_CREDENTIALS,
        LAUNCH_ERR_BUDGET,
        LAUNCH_ERR_WORKTREE,
        LAUNCH_ERR_PROMPT,
        LAUNCH_ERR_ENV,
        LAUNCH_ERR_RENDER,
        LAUNCH_ERR_SPAWN,
        LAUNCH_ERR_EXIT,
        LAUNCH_ERR_PRECHECK,
        LAUNCH_ERR_INTERNAL,
    }
)


def state_path_for(repo_root: Path, config: OrchestratorConfig | None) -> Path:
    cfg = config or OrchestratorConfig()
    return runtime_paths(repo_root, cfg.runtime.state_dir).state_file


def emit_launch_failed(
    state_path: Path | None,
    *,
    role: str,
    harness: str,
    error_class: str,
    error: str,
    model: str = "",
    issue_number: int | None = None,
    pr_number: int | None = None,
    failure_kind: str | None = None,
) -> None:
    try:
        if state_path is None:
            return
        if error_class not in LAUNCH_ERROR_CLASSES:
            logger.warning(
                "launch_failed emitted with unknown error_class %r; "
                "add it to launch_events.LAUNCH_ERROR_CLASSES",
                error_class,
            )
        payload: dict[str, Any] = {
            "role": role,
            "harness": harness,
            "model": model,
            "issue_number": issue_number,
            "pr_number": pr_number,
            "error_class": error_class,
            "error": str(error)[:MAX_ERROR_CHARS],
        }
        if failure_kind is not None:
            payload["failure_kind"] = failure_kind
        from .instrumentation import log_event

        # write-gate-exempt(issue=2246): standalone launch-seam helper; no write_gate receiver in scope, emit is best-effort.
        log_event(state_path, "launch_failed", payload)
    except Exception:  # noqa: BLE001 - instrumentation must never break a launch
        logger.debug("emit_launch_failed swallowed an error", exc_info=True)


def write_launch_sidecar(
    write: Callable[[Path, dict[str, Any]], None], path: Path, value: dict[str, Any]
) -> None:
    try:
        write(path, value)
    except OSError as exc:
        logger.warning("launch Sidecar write failed for %s: %s", path, exc)
