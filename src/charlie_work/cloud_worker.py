"""Launch a claude-cloud worker.

The process this starts is the watcher (``cloud_session.watch``), which stands
in for a cloud session: the fleet tracks its pid, log, worktree and outcome
file exactly as it does a local worker's.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from .claude_code import ClaudeWorkerRecord, launch_claude_worker
from .cloud_session.billing import subscription_env
from .config import WORKER_OUTCOME_FILENAME, OrchestratorConfig

ADAPTER_KIND = "claude-cloud"


def _literal(value: str) -> str:
    """``value`` escaped so ``str.format`` renders it unchanged."""
    return value.replace("{", "{{").replace("}", "}}")


def watcher_command(
    sessions_dir: Path, repo_root: Path, config: OrchestratorConfig
) -> tuple[str, ...]:
    """The watcher command template; the launcher expands the three placeholders.

    ``cloud.launch_prefix`` comes first so a secret store can put the fire
    token into this one process's environment. Every other part is escaped, so
    braces in a configured value, a path or the interpreter reach the process
    as written.
    """
    cloud = config.cloud
    return (
        *(_literal(part) for part in cloud.launch_prefix),
        _literal(sys.executable),
        # -P: the working directory is a checkout a session may have written
        # to, so it must not be importable ahead of the standard library.
        "-P",
        "-m",
        "charlie_work.cloud_session.watch",
        "--issue",
        "{issue_number}",
        "--branch",
        "{branch}",
        "--prompt-path",
        "{prompt_path}",
        "--sessions-dir",
        _literal(str(sessions_dir)),
        "--local-outcome-filename",
        _literal(WORKER_OUTCOME_FILENAME),
        "--poll-seconds",
        str(cloud.poll_seconds),
        "--max-session-minutes",
        str(cloud.max_session_minutes),
        "--session-label",
        _literal(f"fleet-{repo_root.name}"),
        "--trigger-id",
        _literal(cloud.trigger_id),
        "--fire-token-env",
        _literal(cloud.fire_token_env),
        # Last: it takes the rest of the argv.
        "--claude-command",
        *(_literal(part) for part in (cloud.command or ("claude",))),
    )


def launch_cloud_worker(
    issue_number: int,
    branch: str,
    prompt_text: str,
    *,
    repo_root: Path,
    sessions_dir: Path,
    worktrees_dir: Path | None = None,
    worker_env: dict[str, str] | None = None,
    rework: bool = False,
    recovery: dict[str, Any] | None = None,
    base_ref: str = "",
    config: OrchestratorConfig | None = None,
) -> ClaudeWorkerRecord:
    """Create the worktree and start the watcher in it. Never raises.

    The watcher's environment never carries a billing variable, whether it came
    from the orchestrator's own environment or from ``worker_env``.
    """
    resolved = config or OrchestratorConfig()
    return launch_claude_worker(
        issue_number,
        branch,
        prompt_text,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        worktrees_dir=worktrees_dir,
        command_template=watcher_command(sessions_dir, repo_root, resolved),
        env=worker_env,
        rework=rework,
        recovery=recovery,
        base_ref=base_ref,
        config=resolved,
        adapter_kind=ADAPTER_KIND,
        cli_pins=lambda command: command,
        env_filter=subscription_env,
    )
