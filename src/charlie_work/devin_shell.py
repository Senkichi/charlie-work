from __future__ import annotations

import json
import logging
import re
import subprocess
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from charlie_work import process_utils as _process_utils
from charlie_work.ledger_context import ledger_env
from charlie_work.process_utils import CpuPriority, popen_worker
from . import launch_events
from .adapter_launch import (
    CheckoutFailed,
    CheckoutPlan,
    ReviewCheckout,
    SidecarWriteFailed,
    SpawnedWorker,
    WorkerCheckout,
    complete_launch,
    prepare_checkout,
    spawn_ops_for,
    teardown_checkout,
)
from .atomic_write import write_json_atomic
from .claude_code import _events_path, _rotate_old_log
from .config import OrchestratorConfig
from .devin_failure_classification import (  # noqa: F401 (deliberate re-export; #1442 extraction keeps devin_shell under its mark)
    get_rate_limit_defer_until,
)
from .devin_review_mode import (  # noqa: F401 (deliberate re-export; #2069-rework extraction keeps devin_shell under its mark)
    REVIEW_EXEC_SECTION_HEADING,
    _REVIEW_COMMAND_TEMPLATE,
    _REVIEW_EXEC_ALLOWLIST,
    _review_exec_prompt_section,
    _sanitize_review_command_template,
    _write_devin_review_prompt,
    _write_review_permissions,
)
from .env_sanitize import resolve_pytest_cap, resolve_uv_no_sync, sanitize_env
from .state import _canonical_started_at, utc_now
from .subprocess_runner import RunResult, run_captured
from .attempt_resume import apply_resume_notice
from .worktree import apply_rework_conflict_notice


logger = logging.getLogger(__name__)

DEFAULT_COMMAND_TEMPLATE: tuple[str, ...] = (
    "devin",
    "{model_args}",
    "--prompt-file",
    "{prompt_path}",
    "--print",
    "--permission-mode",
    "dangerous",
    "--respect-workspace-trust",
    "false",
)


@dataclass(frozen=True)
class SessionRecord:
    issue_number: int
    branch: str
    worktree_path: str
    prompt_path: str
    command: tuple[str, ...]
    pid: int | None
    started_at: str
    log_path: str
    error: str | None = None
    failure_kind: str | None = None
    process_start_time: float | None = None
    reclaimed: str | None = None
    last_activity_at: str | None = None
    log_bytes: int | None = None
    attempt_ref: str | None = None
    attempt_ahead_of_main: int | None = None
    rate_limit_defer_until: str | None = None
    inconclusive_probe_deferred_count: int = 0
    session_id: str | None = None
    xdist_cap: str | None = None
    uv_no_sync: str | None = None

    def __post_init__(self) -> None:
        canonical = _canonical_started_at(self.started_at, self.process_start_time)
        if canonical != self.started_at:
            object.__setattr__(self, "started_at", canonical)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["command"] = list(self.command)
        return payload

    @staticmethod
    def from_dict(payload: dict[str, Any]) -> SessionRecord:
        command = payload.get("command") or []
        return SessionRecord(
            issue_number=int(payload["issue_number"]),
            branch=str(payload.get("branch", "")),
            worktree_path=str(payload.get("worktree_path", "")),
            prompt_path=str(payload.get("prompt_path", "")),
            command=tuple(str(part) for part in command),
            pid=int(payload["pid"]) if payload.get("pid") is not None else None,
            started_at=str(payload.get("started_at", "")),
            log_path=str(payload.get("log_path", "")),
            error=payload.get("error"),
            failure_kind=payload.get("failure_kind"),
            process_start_time=payload.get("process_start_time"),
            reclaimed=payload.get("reclaimed"),
            last_activity_at=payload.get("last_activity_at"),
            log_bytes=payload.get("log_bytes"),
            attempt_ref=payload.get("attempt_ref"),
            attempt_ahead_of_main=payload.get("attempt_ahead_of_main"),
            rate_limit_defer_until=payload.get("rate_limit_defer_until"),
            inconclusive_probe_deferred_count=int(
                payload.get("inconclusive_probe_deferred_count") or 0
            ),
            session_id=payload.get("session_id"),
            xdist_cap=payload.get("xdist_cap"),
            uv_no_sync=payload.get("uv_no_sync"),
        )


def _sidecar_path(sessions_dir: Path, issue_number: int) -> Path:
    return sessions_dir / f"issue-{issue_number}.json"


def _log_path(sessions_dir: Path, issue_number: int, *, rework: bool = False) -> Path:
    suffix = "-rework.log" if rework else ".log"
    return sessions_dir / f"issue-{issue_number}{suffix}"


def _write_json(path: Path, value: Any) -> None:
    write_json_atomic(path, value)


def _render_command(
    command_template: tuple[str, ...],
    *,
    issue_number: int,
    branch: str,
    prompt_path: Path,
    worker_model: str = "",
) -> tuple[str, ...]:
    model_args = f"--model {worker_model}" if worker_model else ""
    values = {
        "prompt_path": str(prompt_path),
        "issue_number": str(issue_number),
        "branch": branch,
        "model_args": model_args,
    }
    rendered = tuple(part.format(**values) for part in command_template)
    result: list[str] = []
    for part in rendered:
        if not part:
            continue
        if part.startswith("--model "):
            result.extend(part.split())
        else:
            result.append(part)
    return tuple(result)


def launch_devin_session(
    issue_number: int,
    branch: str,
    prompt_path: Path,
    *,
    repo_root: Path,
    sessions_dir: Path,
    worktrees_dir: Path | None = None,
    command_template: tuple[str, ...] = DEFAULT_COMMAND_TEMPLATE,
    worker_model: str = "",
    venv_source: Path | None = None,
    worker_env: dict[str, str] | None = None,
    materialize_dirs: tuple[str, ...] = (),
    rework: bool = False,
    recovery: dict[str, Any] | None = None,
    base_ref: str = "",
    config: OrchestratorConfig | None = None,
    review: bool = False,
    head_sha: str = "",
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
) -> SessionRecord:
    if review:
        command_template = _sanitize_review_command_template(command_template)
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = _log_path(sessions_dir, issue_number, rework=rework)
    _rotate_old_log(_events_path(sessions_dir, issue_number, rework=rework, review=review))
    session_id = str(uuid.uuid4())

    launch_state_path = launch_events.state_path_for(repo_root, config)

    def _emit_launch_failed(
        error_class: str, error: str, *, failure_kind: str | None = None
    ) -> None:
        launch_events.emit_launch_failed(
            launch_state_path,
            role="reviewer" if review else "worker",
            harness="devin-shell",
            model=worker_model,
            issue_number=None if review else issue_number,
            pr_number=issue_number if review else None,
            error_class=error_class,
            error=error,
            failure_kind=failure_kind,
        )

    ops = spawn_ops_for("devin", sessions_dir, issue_number)
    prepared = prepare_checkout(
        CheckoutPlan(
            repo_root=repo_root,
            number=issue_number,
            sessions_dir=sessions_dir,
            spec=ReviewCheckout(head_sha, review_checkouts, legacy_review_checkouts)
            if review
            else WorkerCheckout(
                branch,
                worktrees_dir,
                venv_source,
                materialize_dirs,
                rework,
                recovery,
                base_ref,
                config,
                prior_sidecar=_sidecar_path(sessions_dir, issue_number)
                if recovery is not None
                else None,
            ),
        ),
    )
    if isinstance(prepared, CheckoutFailed):
        record = SessionRecord(
            issue_number=issue_number,
            branch=branch,
            prompt_path=str(prompt_path),
            command=command_template,
            started_at=utc_now(),
            log_path=str(log_path),
            **asdict(prepared),
        )
        launch_events.write_launch_sidecar(
            _write_json, _sidecar_path(sessions_dir, issue_number), record.to_dict()
        )
        _emit_launch_failed(
            launch_events.LAUNCH_ERR_WORKTREE,
            record.error or "",
            failure_kind=prepared.failure_kind,
        )
        return record
    worktree = prepared.worktree

    def _fail(error: str, *, error_class: str) -> SessionRecord:
        record = SessionRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree.path),
            prompt_path=str(prompt_path),
            command=command_template,
            pid=None,
            started_at=utc_now(),
            log_path=str(log_path),
            error=error,
        )
        launch_events.write_launch_sidecar(
            _write_json, _sidecar_path(sessions_dir, issue_number), record.to_dict()
        )
        _emit_launch_failed(error_class, error)
        return record

    if worktree.rework_conflict is not None:
        try:
            existing_prompt = prompt_path.read_text(encoding="utf-8")
            prompt_path.write_text(
                apply_rework_conflict_notice(existing_prompt, worktree.rework_conflict),
                encoding="utf-8",
            )
        except OSError as exc:
            teardown_checkout(prepared)
            return _fail(
                f"failed to append rework conflict notice to prompt file: {exc}",
                error_class=launch_events.LAUNCH_ERR_PROMPT,
            )

    if worktree.resumed_attempt is not None:
        try:
            existing_prompt = prompt_path.read_text(encoding="utf-8")
            prompt_path.write_text(
                apply_resume_notice(existing_prompt, worktree.resumed_attempt),
                encoding="utf-8",
            )
        except OSError as exc:
            teardown_checkout(prepared)
            return _fail(
                f"failed to append attempt-resume notice to prompt file: {exc}",
                error_class=launch_events.LAUNCH_ERR_PROMPT,
            )

    launch_prompt_path = _write_devin_review_prompt(prompt_path) if review else prompt_path
    try:
        command = _render_command(
            command_template,
            issue_number=issue_number,
            branch=branch,
            prompt_path=launch_prompt_path,
            worker_model=worker_model,
        )
    except (KeyError, IndexError, ValueError) as exc:
        teardown_checkout(prepared)
        return _fail(
            f"command template rendering failed: {exc}",
            error_class=launch_events.LAUNCH_ERR_RENDER,
        )

    try:
        sanitized_env = sanitize_env(worktree.path, config=config)
    except OSError as exc:
        teardown_checkout(prepared)
        return _fail(
            f"failed to prepare worker environment: {exc}",
            error_class=launch_events.LAUNCH_ERR_ENV,
        )
    worker_env_dict = {
        **sanitized_env,
        **ledger_env("worker", issue_number),
        **{str(k): str(v) for k, v in (worker_env or {}).items()},
    }
    xdist_cap, xdist_cap_source = resolve_pytest_cap(sanitized_env, worker_env)
    uv_no_sync, uv_no_sync_source = resolve_uv_no_sync(worktree.path, sanitized_env, worker_env)

    if review:
        _write_review_permissions(worktree.path)

    pid: int | None = None
    error: str | None = None
    try:
        with log_path.open("w", encoding="utf-8") as log_handle:
            process = popen_worker(
                list(command),
                priority=CpuPriority.BELOW_NORMAL,
                cwd=str(worktree.path),
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                env=worker_env_dict,
            )
        pid = process.pid
    except OSError as exc:
        teardown_checkout(prepared)
        error = f"failed to launch devin: {exc}"
        _emit_launch_failed(launch_events.LAUNCH_ERR_SPAWN, error)

    snapshot = worktree.attempt_snapshot
    if error is not None:
        record = SessionRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree.path),
            prompt_path=str(prompt_path),
            command=command,
            pid=pid,
            started_at=utc_now(),
            log_path=str(log_path),
            error=error,
            process_start_time=None,
            reclaimed=worktree.reclaimed,
            attempt_ref=snapshot.ref_name if snapshot else None,
            attempt_ahead_of_main=snapshot.ahead_of_main_count if snapshot else None,
            session_id=session_id,
            xdist_cap=None,
            uv_no_sync=None,
        )
        launch_events.write_launch_sidecar(
            _write_json, _sidecar_path(sessions_dir, issue_number), record.to_dict()
        )
        return record

    def announce(spawned: SpawnedWorker) -> None:
        logger.info(
            "worker launch: adapter=devin-shell issue=%s worktree=%s pid=%s session_id=%s "
            "xdist_cap=%s(%s) uv_no_sync=%s(%s) at=%s",
            issue_number,
            worktree.path,
            spawned.pid,
            session_id,
            xdist_cap,
            xdist_cap_source,
            uv_no_sync,
            uv_no_sync_source,
            datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        )

    def record_for(spawned: SpawnedWorker) -> SessionRecord:
        return SessionRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree.path),
            prompt_path=str(prompt_path),
            command=command,
            pid=spawned.pid,
            started_at=utc_now(),
            log_path=str(log_path),
            error=None,
            process_start_time=spawned.process_start_time,
            reclaimed=worktree.reclaimed,
            attempt_ref=snapshot.ref_name if snapshot else None,
            attempt_ahead_of_main=snapshot.ahead_of_main_count if snapshot else None,
            session_id=session_id,
            xdist_cap=xdist_cap,
            uv_no_sync=uv_no_sync,
        )

    result = complete_launch(
        process,
        checkout_path=worktree.path,
        session_id=session_id,
        outcome_worktree=None if review else worktree.path,
        record_for=record_for,
        ops=ops,
        announce=announce,
    )
    if isinstance(result, SidecarWriteFailed):
        teardown_checkout(prepared)
        _emit_launch_failed(launch_events.LAUNCH_ERR_INTERNAL, result.error)
        record = replace(
            result.record, pid=None, error=result.error, xdist_cap=None, uv_no_sync=None
        )
        launch_events.write_launch_sidecar(
            _write_json, _sidecar_path(sessions_dir, issue_number), record.to_dict()
        )
        return record
    return result


_DEVIN_SIDECAR_STEM_RE = re.compile(r"^issue-\d+$")


def read_session_records(sessions_dir: Path) -> list[SessionRecord]:
    if not sessions_dir.is_dir():
        return []
    records: list[SessionRecord] = []
    for path in sorted(sessions_dir.glob("issue-*.json")):
        if not _DEVIN_SIDECAR_STEM_RE.match(path.stem):
            continue
        try:
            with path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        try:
            records.append(SessionRecord.from_dict(payload))
        except (KeyError, TypeError, ValueError):
            continue
    return records


def probe_devin(
    repo_root: Path, *, command: tuple[str, ...] = ("devin", "--version")
) -> RunResult:
    return run_captured(list(command), cwd=repo_root, timeout_seconds=30)


def _get_process_start_time(pid: int) -> float | None:
    return _process_utils.get_process_start_time(pid)


__all__ = [
    "DEFAULT_COMMAND_TEMPLATE",
    "SessionRecord",
    "launch_devin_session",
    "read_session_records",
    "probe_devin",
    "get_rate_limit_defer_until",
    "_get_process_start_time",
    "_sidecar_path",
]
