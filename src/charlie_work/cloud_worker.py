"""Launch a claude-cloud worker, and let its session go when the watcher is reaped.

The process the launch starts is the watcher (``cloud_session.watch``), which
stands in for a cloud session: the fleet tracks its pid, log, worktree and
outcome file exactly as it does a local worker's. The launch also records, in
the worker's sidecar, the command that stops the session if the watcher dies
before the session finishes; the reap starts it (``release_on_reap``).
"""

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
    """``value`` escaped so ``str.format`` renders it unchanged."""
    return value.replace("{", "{{").replace("}", "}}")


def watcher_command(
    sessions_dir: Path,
    repo_root: Path,
    config: OrchestratorConfig,
    *,
    visibility: str | None = None,
    rework: bool = False,
) -> tuple[str, ...]:
    """The watcher command template; the launcher expands the three placeholders.

    ``cloud.launch_prefix`` comes first so a secret store can put the fire
    token into this one process's environment. Every other part is escaped, so
    braces in a configured value, a path or the interpreter reach the process
    as written. ``visibility`` is the repo's visibility as the launcher read it
    (:func:`_launcher_visibility`); the watcher looks it up itself without one.
    ``rework`` tells the watcher the branch already has a pull request, which
    changes the outcome it accepts and the protocol it gives the session.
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
        *(("--allow-public-repo",) if cloud.allow_public_repo else ()),
        *(("--rework",) if rework else ()),
        *(("--repo-visibility", visibility) if visibility in VISIBILITIES else ()),
        # Last: it takes the rest of the argv.
        "--claude-command",
        *(_literal(part) for part in (cloud.command or ("claude",))),
    )


def _launcher_visibility(repo_root: Path, config: OrchestratorConfig) -> str | None:
    """The repo's visibility, read in this process's environment. Never raises.

    The watcher runs in a sanitised worker environment (``env_sanitize``), which
    has no ``gh`` login unless ``cloud.worker_env`` supplies a token, so its own
    lookup fails there. ``None`` when the config allows a public repo (the watcher
    does not check then) or the lookup fails; the watcher then looks it up itself
    and refuses to start when it cannot read it either.
    """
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
    """The argv that stops the issue's recorded session and removes its branches.

    It carries no secret: the stop message and the branch removals need only
    the CLI and git, run from ``repo_root``. It names the fire token's variable
    (never its value) so the release process, and the reap that starts it,
    can keep that variable out of their environments. It is a list, never a
    template, so every part reaches the process as written. The reap appends
    ``--expect-session`` (``release_on_reap``).
    """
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
        # Last: it takes the rest of the arguments up to the next flag.
        "--claude-command",
        *(config.cloud.command or ("claude",)),
    ]


def _record_release_command(
    sessions_dir: Path, record: ClaudeWorkerRecord, repo_root: Path, config: OrchestratorConfig
) -> None:
    """Add the release command to the launched worker's sidecar. Never raises.

    ``ClaudeWorkerRecord`` has a fixed field set, so the command is added to the
    sidecar's JSON after the launch has written it.
    """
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
    """The release command the launch recorded in ``sidecar``, or None when there is no usable one."""
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    argv = payload.get(RELEASE_ARGV_KEY) if isinstance(payload, dict) else None
    if isinstance(argv, list) and argv and all(isinstance(part, str) for part in argv):
        return argv
    return None


def _release_env(argv: list[str]) -> dict[str, str]:
    """The environment of the release process: the subscription's, less the fire token variable.

    The variable is the one ``--fire-token-env`` in ``argv`` names; a command
    without it leaves the environment as the subscription filter returns it.
    """
    env = subscription_env(os.environ)
    if "--fire-token-env" in argv[:-1]:
        take_variable(env, argv[argv.index("--fire-token-env") + 1])
    return env


def release_on_reap(
    sidecar: Path, sessions_dir: Path, issue_number: int, *, write_gate: WriteGate | None
) -> None:
    """Hand the issue's session to a detached release process, unless it already finished.

    The release (a stop message and two branch removals over the network) runs
    in its own process, so the dead-worker sweep that calls this never waits
    on it. The command is pinned to the attempt and session recorded now
    (``--expect-attempt``, ``--expect-session``), so a newer attempt's
    session, begun before the release process looks, is left alone. A record
    with no session id gets no release: an empty pin would match a newer
    record. Nothing here raises for a session that cannot be released: the
    next attempt's watcher retries the stop before it starts, and refuses to
    start while the stop is undelivered and the session is younger than
    ``cloud.max_session_minutes`` plus one poll interval. ``sidecar`` is
    the worker's sidecar, which holds the command to run, and must still
    exist. The release process's standard error is its log file, so a failure
    before it can log leaves a trace there.

    ``write_gate`` carries the ``cloud_session_release_started`` event; with
    None the release starts and no event is written. Raises ``TypeError`` for a
    ``write_gate`` that is neither None nor a ``WriteGate``, before anything starts.
    """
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
    """Create the worktree and start the watcher in it. Never raises.

    The watcher's environment never carries a billing variable, whether it came
    from the orchestrator's own environment or from ``worker_env``. A launched
    worker's sidecar also records the command that releases its session.
    """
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
    """Launch one claude-cloud worker for ``request``. Never raises.

    The dispatch-table entry for ``claude-cloud`` in ``adapters`` calls this
    for each request. A prompt that cannot be read and a launch that raises both
    come back as failed results, each with one ``launch_failed`` event.
    """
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
