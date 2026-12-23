from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from ..adapters import AdapterSettings, SessionDispatchResult, SessionRequest
    from ..subprocess_runner import RunResult


class LaunchOutcome(Protocol):
    error: str | None
    pid: int | None


class ReviewLauncher(Protocol):
    def launch(self, harness: str, **kwargs: Any) -> LaunchOutcome: ...


class WorkerLauncher(Protocol):
    def launch(
        self,
        repo_root: Path,
        manifest_path: Path,
        results_path: Path,
        settings: AdapterSettings,
        requests: list[SessionRequest],
    ) -> list[SessionDispatchResult]: ...


class DecideLauncher(Protocol):
    def launch(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: int,
        stdin: str,
    ) -> RunResult: ...


@dataclass(frozen=True)
class ForemanPassStart:
    child: Any | None = None
    error: str | None = None


class ForemanPassLauncher(Protocol):
    def launch(self, argv: tuple[str, ...], *, cwd: Path) -> ForemanPassStart: ...


class RealForemanPassLauncher:
    def launch(self, argv: tuple[str, ...], *, cwd: Path) -> ForemanPassStart:
        import subprocess

        from ..subprocess_runner import no_console_window_kwargs

        try:
            child = subprocess.Popen(
                list(argv),
                cwd=str(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **no_console_window_kwargs(),
            )
        except OSError as exc:
            return ForemanPassStart(error=f"{type(exc).__name__}: {exc}")
        return ForemanPassStart(child=child)


def error_record(
    harness: str,
    kwargs: dict[str, Any],
    error: str,
    *,
    error_class: str | None = None,
) -> LaunchOutcome:
    from .. import launch_events
    from ..claude_code import ClaudeWorkerRecord
    from ..state import utc_now

    record = ClaudeWorkerRecord(
        issue_number=int(kwargs.get("pr_number") or 0),
        branch=str(kwargs.get("branch") or ""),
        worktree_path="",
        prompt_path=str(kwargs.get("prompt_path") or ""),
        command=(),
        pid=None,
        started_at=utc_now(),
        log_path="",
        error=error,
        adapter_kind=harness,
    )
    repo_root = kwargs.get("repo_root")
    if repo_root is not None:
        launch_events.emit_launch_failed(
            launch_events.state_path_for(repo_root, kwargs.get("config")),
            role="reviewer",
            harness=harness,
            model=str(kwargs.get("model_override") or ""),
            pr_number=record.issue_number or None,
            error_class=error_class or launch_events.LAUNCH_ERR_INTERNAL,
            error=error,
        )
    return record


def worker_error_results(
    repo_root: Path,
    settings: AdapterSettings,
    requests: list[SessionRequest],
    error: str,
    *,
    error_class: str | None = None,
) -> list[SessionDispatchResult]:
    from .. import launch_events
    from ..adapters import SessionDispatchResult

    results = []
    for request in requests:
        launch_events.emit_launch_failed(
            launch_events.state_path_for(repo_root, settings.config),
            role="worker",
            harness=settings.adapter,
            model=settings.worker_model
            or (settings.config.worker.model if settings.config else ""),
            issue_number=request.issue_number,
            error_class=error_class or launch_events.LAUNCH_ERR_INTERNAL,
            error=error,
        )
        results.append(
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter=settings.adapter,
                ok=False,
                error=error,
            )
        )
    return results


class RealReviewLauncher:
    def launch(self, harness: str, **kwargs: Any) -> LaunchOutcome:
        from .. import review_launch

        launcher = review_launch._REVIEW_LAUNCHERS.get(harness)
        if launcher is None:
            return error_record(
                harness,
                kwargs,
                f"unsupported reviewer harness: {harness!r}",
                error_class="config",
            )
        try:
            return launcher(**kwargs)
        except Exception as exc:
            return error_record(harness, kwargs, f"{type(exc).__name__}: {exc}")


class RealWorkerLauncher:
    def launch(
        self,
        repo_root: Path,
        manifest_path: Path,
        results_path: Path,
        settings: AdapterSettings,
        requests: list[SessionRequest],
    ) -> list[SessionDispatchResult]:
        from .. import adapters

        try:
            return adapters.dispatch_sessions(
                repo_root, manifest_path, results_path, settings, requests
            )
        except Exception as exc:
            return worker_error_results(repo_root, settings, requests, f"launch failed: {exc}")


class RealDecideLauncher:
    def launch(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout_seconds: int,
        stdin: str,
    ) -> RunResult:
        from ..subprocess_runner import run_captured

        return run_captured(
            list(argv),
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            stdin=stdin,
            base_env=dict(env),
        )
