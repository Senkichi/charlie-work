from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from .atomic_write import write_json_atomic
from .claude_code import ClaudeWorkerRecord, launch_claude_worker
from .cloud_session import state as cloud_state
from .cloud_session.billing import subscription_env
from .cloud_session.secret_env import take_variable
from .cloud_session.visibility import VISIBILITIES, repo_visibility
from .config import WORKER_OUTCOME_FILENAME, OrchestratorConfig
from .dispatch_results import (
    SessionDispatchResult,
    _emit_launch_failed,
    _launch_exc_result,
    _record_result,
    _result,
)
from . import launch_events, worker_fate
from .worker_launch import CpuPriority, popen_worker
from .write_gate import WriteGate, require_write_gate

if TYPE_CHECKING:
    from .adapters import AdapterSettings, SessionRequest

logger = logging.getLogger(__name__)

ADAPTER_KIND = "claude-cloud"
RELEASE_ARGV_KEY = "release_argv"


def _literal(value: str) -> str:
    return value.replace("{", "{{").replace("}", "}}")


def watcher_command(
    sessions_dir: Path,
    repo_root: Path,
    config: OrchestratorConfig,
    *,
    visibility: str | None = None,
    rework: bool = False,
) -> tuple[str, ...]:
    cloud = config.cloud
    return (
        *(_literal(part) for part in cloud.launch_prefix),
        _literal(sys.executable),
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
        *(("--allow-public-repo",) if cloud.allow_public_repo else ()),
        *(("--rework",) if rework else ()),
        *(("--repo-visibility", visibility) if visibility in VISIBILITIES else ()),
        "--claude-command",
        *(_literal(part) for part in (cloud.command or ("claude",))),
    )


def _launcher_visibility(repo_root: Path, config: OrchestratorConfig) -> str | None:
    if config.cloud.allow_public_repo:
        return None
    found = repo_visibility(repo_root)
    if found is None:
        logger.warning(
            "claude-cloud: could not read the visibility of %s with this process's gh; "
            "the watcher will refuse to start unless it can read it itself",
            repo_root,
        )
    return found


def release_log_path(sessions_dir: Path, issue_number: int) -> Path:
    return sessions_dir / f"issue-{issue_number}.cloud-release.log"


def release_command(
    issue_number: int, sessions_dir: Path, repo_root: Path, config: OrchestratorConfig
) -> list[str]:
    token_env = config.cloud.fire_token_env
    return [
        sys.executable,
        "-P",
        "-m",
        "charlie_work.cloud_session.watch",
        "--release-only",
        "--issue",
        str(issue_number),
        "--sessions-dir",
        str(sessions_dir),
        "--repo-root",
        str(repo_root),
        "--log-file",
        str(release_log_path(sessions_dir, issue_number)),
        *(("--fire-token-env", token_env) if token_env.strip() else ()),
        "--claude-command",
        *(config.cloud.command or ("claude",)),
    ]


def _record_release_command(
    sessions_dir: Path, record: ClaudeWorkerRecord, repo_root: Path, config: OrchestratorConfig
) -> None:
    profile = worker_fate.profile_for(ADAPTER_KIND)
    if profile is None or profile.sidecar is None:
        logger.warning("claude-cloud has no sidecar profile; no release command recorded")
        return
    path = profile.sidecar.path(sessions_dir, record.issue_number)
    argv = release_command(record.issue_number, sessions_dir, repo_root, config)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("the sidecar is not a JSON object")
        write_json_atomic(path, {**payload, RELEASE_ARGV_KEY: argv})
    except (OSError, ValueError) as exc:
        logger.warning(
            "claude-cloud issue %s: could not record the release command in %s: %s",
            record.issue_number,
            path.name,
            exc,
        )


def _stored_release_argv(sidecar: Path) -> list[str] | None:
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    argv = payload.get(RELEASE_ARGV_KEY) if isinstance(payload, dict) else None
    if isinstance(argv, list) and argv and all(isinstance(part, str) for part in argv):
        return argv
    return None


def _release_env(argv: list[str]) -> dict[str, str]:
    env = subscription_env(os.environ)
    if "--fire-token-env" in argv[:-1]:
        take_variable(env, argv[argv.index("--fire-token-env") + 1])
    return env


def release_on_reap(
    sidecar: Path, sessions_dir: Path, issue_number: int, *, write_gate: WriteGate | None
) -> None:
    if write_gate is not None:
        write_gate = require_write_gate(write_gate)
    recorded = cloud_state.load(cloud_state.state_path(sessions_dir, issue_number))
    if recorded is None or recorded.finished:
        return
    argv = _stored_release_argv(sidecar)
    if argv is None:
        logger.warning(
            "claude-cloud issue %s: session %s may still be running; %s holds no release command",
            issue_number,
            recorded.session_id,
            sidecar.name,
        )
        return
    if not recorded.session_id:
        logger.warning(
            "claude-cloud issue %s: attempt %s has no session id; no release started",
            issue_number,
            recorded.attempt,
        )
        return
    pinned = [
        *argv,
        "--expect-session",
        recorded.session_id,
        "--expect-attempt",
        str(recorded.attempt),
    ]
    try:
        with ExitStack() as stack:
            try:
                stderr: IO[bytes] | int = stack.enter_context(
                    release_log_path(sessions_dir, issue_number).open("ab")
                )
            except OSError:
                stderr = subprocess.DEVNULL
            popen_worker(
                pinned,
                priority=CpuPriority.BELOW_NORMAL,
                cwd=str(sessions_dir),
                env=_release_env(argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
            )
    except OSError as exc:
        logger.warning(
            "claude-cloud issue %s: session %s may still be running; the release did not start: %s",
            issue_number,
            recorded.session_id,
            exc,
        )
        return
    if write_gate is None:
        logger.info(
            "claude-cloud issue %s: release of session %s started",
            issue_number,
            recorded.session_id,
        )
        return
    write_gate.log_event(  # event-consumer: audit-only -- the release process records its own outcome in the session record and its log; this marks only that the reap handed the session over.
        "cloud_session_release_started",
        {"issue_number": issue_number, "session_id": recorded.session_id},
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
    resolved = config or OrchestratorConfig()
    record = launch_claude_worker(
        issue_number,
        branch,
        prompt_text,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        worktrees_dir=worktrees_dir,
        command_template=watcher_command(
            sessions_dir,
            repo_root,
            resolved,
            visibility=_launcher_visibility(repo_root, resolved),
            rework=rework,
        ),
        env=worker_env,
        rework=rework,
        recovery=recovery,
        base_ref=base_ref,
        config=resolved,
        adapter_kind=ADAPTER_KIND,
        cli_pins=lambda command: command,
        env_filter=subscription_env,
    )
    if record.error is None:
        _record_release_command(sessions_dir, record, repo_root, resolved)
    return record


def run_claude_cloud_adapter(
    repo_root: Path,
    request: SessionRequest,
    sessions_dir: Path,
    settings: AdapterSettings,
) -> SessionDispatchResult:
    model = settings.config.worker.model if settings.config else ""
    try:
        prompt_text = request.prompt_path.read_text(encoding="utf-8")
    except OSError as exc:
        _emit_launch_failed(
            repo_root,
            settings,
            request,
            harness=ADAPTER_KIND,
            model=model,
            error_class=launch_events.LAUNCH_ERR_PROMPT,
            error=str(exc),
        )
        return _result(request, adapter=ADAPTER_KIND, ok=False, error=str(exc))
    try:
        record = launch_cloud_worker(
            request.issue_number,
            request.branch_name,
            prompt_text,
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            worktrees_dir=settings.worktrees_dir,
            worker_env=settings.worker_env,
            rework=request.rework,
            recovery=request.recovery,
            base_ref=settings.base_ref,
            config=settings.config,
        )
    except Exception as exc:
        return _launch_exc_result(
            repo_root, settings, request, adapter=ADAPTER_KIND, model=model, exc=exc
        )
    return _record_result(request, ADAPTER_KIND, record)
