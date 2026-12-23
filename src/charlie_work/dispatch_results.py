from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import launch_events

if TYPE_CHECKING:
    from .adapters import AdapterSettings, SessionRequest


@dataclass(frozen=True)
class SessionDispatchResult:
    issue_number: int
    issue_title: str
    prompt_path: str
    branch_name: str
    adapter: str
    ok: bool
    command: str | list[str] | None = None
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    error: str | None = None
    reclaimed: str | None = None
    pid: int | None = None
    process_start_time: float | None = None
    failure_kind: str | None = None
    worktree_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "issue_number": self.issue_number,
            "issue_title": self.issue_title,
            "prompt_path": self.prompt_path,
            "branch_name": self.branch_name,
            "adapter": self.adapter,
            "ok": self.ok,
            "command": self.command,
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "error": self.error,
            "reclaimed": self.reclaimed,
            "pid": self.pid,
            "process_start_time": self.process_start_time,
            "failure_kind": self.failure_kind,
            "worktree_path": self.worktree_path,
        }


def _emit_launch_failed(
    repo_root: Path,
    settings: AdapterSettings,
    request: SessionRequest,
    *,
    harness: str,
    error_class: str,
    error: str,
    model: str = "",
) -> None:
    launch_events.emit_launch_failed(
        launch_events.state_path_for(repo_root, settings.config),
        role="worker",
        harness=harness,
        model=model,
        issue_number=request.issue_number,
        error_class=error_class,
        error=error,
    )


def _record_result(request: SessionRequest, adapter: str, record: Any) -> SessionDispatchResult:
    ok = record.error is None and record.pid is not None
    return _result(
        request,
        adapter=adapter,
        ok=ok,
        command=list(record.command),
        error=record.error if not ok else None,
        reclaimed=record.reclaimed,
        pid=record.pid,
        process_start_time=record.process_start_time,
        failure_kind=record.failure_kind,
        worktree_path=record.worktree_path,
    )


def _launch_exc_result(
    repo_root: Path,
    settings: AdapterSettings,
    request: SessionRequest,
    *,
    adapter: str,
    model: str,
    exc: Exception,
) -> SessionDispatchResult:
    error = f"launch failed: {exc}"
    _emit_launch_failed(
        repo_root,
        settings,
        request,
        harness=adapter,
        model=model,
        error_class=launch_events.LAUNCH_ERR_INTERNAL,
        error=error,
    )
    return _result(request, adapter=adapter, ok=False, error=error)


def _result(
    request: SessionRequest,
    *,
    adapter: str,
    ok: bool,
    command: str | list[str] | None = None,
    returncode: int | None = None,
    stdout: str = "",
    stderr: str = "",
    error: str | None = None,
    reclaimed: str | None = None,
    pid: int | None = None,
    process_start_time: float | None = None,
    failure_kind: str | None = None,
    worktree_path: str = "",
) -> SessionDispatchResult:
    return SessionDispatchResult(
        issue_number=request.issue_number,
        issue_title=request.issue_title,
        prompt_path=str(request.prompt_path),
        branch_name=request.branch_name,
        adapter=adapter,
        ok=ok,
        command=command,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        error=error,
        reclaimed=reclaimed,
        pid=pid,
        process_start_time=process_start_time,
        failure_kind=failure_kind,
        worktree_path=worktree_path,
    )
