from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from ..git_retry import run_git_with_retry
from ..safe_ref import require_valid_ref_name
from ..subprocess_runner import RunResult, run_captured

logger = logging.getLogger(__name__)

EVENT_KIND = "review_packet_diff_unavailable"

GIT_FETCH_TIMEOUT_SECONDS = 300

GIT_DIFF_TIMEOUT_SECONDS = 120


def base_ref_from_rest_pr(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    base = payload.get("base")
    if not isinstance(base, dict):
        return None
    ref = base.get("ref")
    if not isinstance(ref, str) or not ref.strip():
        return None
    try:
        return require_valid_ref_name(ref, context="pr_diff fallback baseRefName")
    except ValueError:
        return None


def _git_error_text(result: RunResult, fallback: str) -> str:
    text = result.stderr.strip() or (result.error or "").strip()
    return text or fallback


def local_pr_diff(repo_root: Path, pr_number: int, base_ref: str) -> str | None:
    fetch = run_git_with_retry(
        ["git", "fetch", "origin", f"pull/{pr_number}/head"],
        cwd=repo_root,
        timeout_seconds=GIT_FETCH_TIMEOUT_SECONDS,
    )
    if not fetch.ok:
        logger.warning(
            "local_pr_diff #%d: git fetch origin pull/%d/head failed (%s)",
            pr_number,
            pr_number,
            _git_error_text(fetch, "command exited non-zero"),
        )
        return None
    diff = run_captured(
        ["git", "diff", "--merge-base", f"origin/{base_ref}", "FETCH_HEAD"],
        cwd=repo_root,
        timeout_seconds=GIT_DIFF_TIMEOUT_SECONDS,
    )
    if not diff.ok:
        logger.warning(
            "local_pr_diff #%d: git diff --merge-base origin/%s FETCH_HEAD failed (%s)",
            pr_number,
            base_ref,
            _git_error_text(diff, "command exited non-zero"),
        )
        return None
    return diff.stdout


def emit_unavailable_event(
    repo_root: Path | None,
    state_dir: str | None,
    pr_number: int,
    error: str,
) -> None:
    if repo_root is None:
        return
    try:
        from ..instrumentation import log_event
        from .. import layout
        from ..paths import runtime_paths

        state_path = runtime_paths(
            repo_root, state_dir or layout.DEFAULT_STATE_DIR, check_phantom=False
        ).state_file
        # write-gate-exempt(issue=1807): observability-only event write, mirroring outbound_body_guard.py's own stage-2 raw log_event
        log_event(
            state_path,
            EVENT_KIND,
            {"pr_number": pr_number, "error": error[:500]},
            repo=repo_root.name,
        )
    except Exception:  # noqa: BLE001 -- telemetry only
        logger.debug(
            "review_packet_diff_unavailable event for PR #%d could not be recorded",
            pr_number,
            exc_info=True,
        )
