from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import atomic_write, launch_events, layout
from .config import ApiWorkerConfig, OrchestratorConfig
from .dead_sidecar_guard import classify_dead_sidecars

from .dispatch_results import (
    SessionDispatchResult,
    _emit_launch_failed,
    _launch_exc_result,
    _record_result,
    _result,
)
from .github import label_names
from .harnesses import WORKER_HARNESSES
from .subprocess_runner import run_captured


@dataclass(frozen=True)
class SessionRequest:
    issue_number: int
    issue_title: str
    prompt_path: Path
    branch_name: str
    rework: bool = False
    recovery: dict[str, Any] | None = None
    labels: tuple[str, ...] = ()

    @classmethod
    def for_issue(cls, issue: dict[str, Any], number: int, prompt: Path, branch: str, **kw: Any):
        title, labels = str(issue.get("title") or ""), tuple(sorted(label_names(issue)))
        return cls(number, title, prompt, branch, labels=labels, **kw)


@dataclass(frozen=True)
class AdapterSettings:
    adapter: str = "manual"
    dispatch_command: str | tuple[str, ...] = ""
    command_timeout_seconds: int = 300
    sessions_dir: Path | None = None
    shell_command: tuple[str, ...] = ()
    claude_command: tuple[str, ...] = ()
    opencode_command: tuple[str, ...] = ()
    worktrees_dir: Path | None = None
    venv_source: Path | None = None
    worker_env: dict[str, str] = field(default_factory=dict)
    worker_model: str = ""
    materialize_dirs: tuple[str, ...] = ()
    dry_run: bool = False
    base_ref: str = ""
    launch_stagger_seconds: int = 0
    tee_stream_json: bool = True
    api_worker_config: ApiWorkerConfig | None = None
    config: OrchestratorConfig | None = None
    role: str = ""


def _dispatch_manual(
    repo_root: Path,
    requests: list[SessionRequest],
    sessions_dir: Path,
    settings: AdapterSettings,
) -> list[SessionDispatchResult]:
    return [_manual_result(request) for request in requests]


def _dispatch_command(
    repo_root: Path,
    requests: list[SessionRequest],
    sessions_dir: Path,
    settings: AdapterSettings,
) -> list[SessionDispatchResult]:
    return [_run_command_adapter(repo_root, request, settings) for request in requests]


def _dispatch_devin_shell(
    repo_root: Path,
    requests: list[SessionRequest],
    sessions_dir: Path,
    settings: AdapterSettings,
) -> list[SessionDispatchResult]:
    return _launch_staggered(
        requests,
        lambda request: _run_devin_shell_adapter(repo_root, request, sessions_dir, settings),
        settings.launch_stagger_seconds,
    )


def _dispatch_claude_code(
    repo_root: Path,
    requests: list[SessionRequest],
    sessions_dir: Path,
    settings: AdapterSettings,
) -> list[SessionDispatchResult]:
    return _launch_staggered(
        requests,
        lambda request: _run_claude_code_adapter(repo_root, request, sessions_dir, settings),
        settings.launch_stagger_seconds,
    )


def _dispatch_api(
    repo_root: Path,
    requests: list[SessionRequest],
    sessions_dir: Path,
    settings: AdapterSettings,
) -> list[SessionDispatchResult]:
    return _launch_staggered(
        requests,
        lambda request: _run_api_adapter(repo_root, request, sessions_dir, settings),
        settings.launch_stagger_seconds,
    )


def _dispatch_opencode(
    repo_root: Path,
    requests: list[SessionRequest],
    sessions_dir: Path,
    settings: AdapterSettings,
) -> list[SessionDispatchResult]:
    return _launch_staggered(
        requests,
        lambda request: _run_opencode_adapter(repo_root, request, sessions_dir, settings),
        settings.launch_stagger_seconds,
    )


def _dispatch_claude_cloud(
    repo_root: Path,
    requests: list[SessionRequest],
    sessions_dir: Path,
    settings: AdapterSettings,
) -> list[SessionDispatchResult]:
    from .cloud_worker import run_claude_cloud_adapter

    return _launch_staggered(
        requests,
        lambda request: run_claude_cloud_adapter(repo_root, request, sessions_dir, settings),
        settings.launch_stagger_seconds,
    )


_ADAPTER_DISPATCHERS: dict[
    str, Callable[[Path, list[SessionRequest], Path, AdapterSettings], list[SessionDispatchResult]]
] = {
    "manual": _dispatch_manual,
    "command": _dispatch_command,
    "devin-shell": _dispatch_devin_shell,
    "claude-code": _dispatch_claude_code,
    "api": _dispatch_api,
    "opencode": _dispatch_opencode,
    "claude-cloud": _dispatch_claude_cloud,
}

assert set(_ADAPTER_DISPATCHERS) == WORKER_HARNESSES, (
    "adapters._ADAPTER_DISPATCHERS must dispatch exactly the harnesses "
    "harnesses.WORKER_HARNESSES declares valid -- keep both in sync"
)


def dispatch_sessions(
    repo_root: Path,
    manifest_path: Path,
    results_path: Path,
    settings: AdapterSettings,
    requests: list[SessionRequest],
) -> list[SessionDispatchResult]:
    adapter = settings.adapter
    write_session_manifest(manifest_path, requests, adapter=adapter)
    sessions_dir = settings.sessions_dir or manifest_path.parent / layout.SESSIONS_DIRNAME
    if settings.dry_run:
        results = [_dry_run_result(request, adapter) for request in requests]
    else:
        dispatcher = _ADAPTER_DISPATCHERS.get(adapter)
        if dispatcher is None:
            for request in requests:
                _emit_launch_failed(
                    repo_root,
                    settings,
                    request,
                    harness=adapter,
                    error_class=launch_events.LAUNCH_ERR_CONFIG,
                    error=f"Unsupported Devin adapter: {adapter}",
                )
            results = [
                _result(
                    request,
                    adapter=adapter,
                    ok=False,
                    error=f"Unsupported Devin adapter: {adapter}",
                )
                for request in requests
            ]
        else:
            for request in requests:
                classify_dead_sidecars(sessions_dir, request.issue_number, settings.config)
            results = dispatcher(repo_root, requests, sessions_dir, settings)
    write_session_results(results_path, results)
    return results


def _launch_staggered(
    requests: list[SessionRequest],
    launch: Callable[[SessionRequest], SessionDispatchResult],
    stagger_seconds: int,
) -> list[SessionDispatchResult]:
    results: list[SessionDispatchResult] = []
    for index, request in enumerate(requests):
        if index > 0 and stagger_seconds > 0:
            time.sleep(stagger_seconds)
        results.append(launch(request))
    return results


def manifest_adapter_label(kinds: set[str]) -> str:
    if len(kinds) == 1:
        return next(iter(kinds))
    return "mixed"


def write_session_manifest(
    path: Path, requests: list[SessionRequest], *, adapter: str = "manual"
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "adapter": adapter,
        "instructions": _instructions(adapter),
        "sessions": [_request_dict(request) for request in requests],
    }
    _write_json(path, payload)


def write_session_results(path: Path, results: list[SessionDispatchResult]) -> None:
    payload = {"results": [result.to_dict() for result in results]}
    _write_json(path, payload)


def _instructions(adapter: str) -> list[str]:
    if adapter == "command":
        return [
            "Worker sessions are launched by the configured command adapter.",
            "Each command receives one issue prompt and must create exactly one worker session.",
            "Only successful command results are labeled in progress.",
        ]
    if adapter == "devin-shell":
        return [
            "Worker sessions were launched headless via the devin CLI (non-blocking).",
            "Per-session sidecar JSON and logs live under the sessions directory.",
            "Use doctor to probe the adapter and surface stale or failed sessions.",
        ]
    if adapter == "claude-code":
        return [
            "Claude Code workers were launched headless in isolated git worktrees.",
            "Per-worker sidecar JSON and logs live under the sessions directory.",
            "Never remove a worktree before deleting its .venv junction.",
        ]
    if adapter == "api":
        return [
            "API workers were launched headless via the Claude Code CLI against a",
            "configured Anthropic-compatible provider endpoint (adapter_kind: api).",
            "Per-worker sidecar JSON (issue-<n>.api.json) and logs live under the",
            "sessions directory; the provider env is injected into the child process",
            "only — the API key never appears in sidecars, logs, or argv.",
        ]
    if adapter == "opencode":
        return [
            "opencode workers were launched headless (`opencode run`) in isolated git",
            "worktrees. Per-worker sidecar JSON (issue-<n>.opencode.json) and logs live",
            "under the sessions directory.",
        ]
    if adapter == "claude-cloud":
        return [
            "Each request launches a local watcher that starts a Claude cloud session on",
            "the repo's cloud task and waits for its outcome. Per-worker sidecar JSON",
            "(issue-<n>.cloud.json) and the watcher's log live under the sessions directory.",
        ]
    if adapter == "mixed":
        return [
            "This manifest combines sessions launched by more than one worker",
            "harness in the same pass — normally the configured worker harness",
            "plus the rescue tier's claude-code reviewer-as-rescue-worker",
            "(issue #626).",
            "Each session's adapter is recorded in the dispatch results file, not in",
            "this manifest's top-level adapter field. Consult the results file for",
            "per-session adapter_kind, provider, and launch status.",
        ]
    return [
        "Open one Devin worker session per request.",
        "Paste the prompt file contents as the worker task.",
        "Keep each worker bound to exactly one GitHub issue.",
        "When an API adapter is available, replace this manifest consumer without changing orchestrator state.",
    ]


def _request_dict(request: SessionRequest) -> dict[str, Any]:
    return {
        "issue_number": request.issue_number,
        "issue_title": request.issue_title,
        "prompt_path": str(request.prompt_path),
        "branch_name": request.branch_name,
        "rework": request.rework,
        "recovery": request.recovery,
    }


def _manual_result(request: SessionRequest) -> SessionDispatchResult:
    return _result(request, adapter="manual", ok=True)


def _dry_run_result(request: SessionRequest, adapter: str) -> SessionDispatchResult:
    return _result(
        request,
        adapter=adapter,
        ok=True,
        error=None,
    )


def _run_devin_shell_adapter(
    repo_root: Path,
    request: SessionRequest,
    sessions_dir: Path,
    settings: AdapterSettings,
) -> SessionDispatchResult:
    from .devin_shell import DEFAULT_COMMAND_TEMPLATE, launch_devin_session

    try:
        record = launch_devin_session(
            request.issue_number,
            request.branch_name,
            request.prompt_path,
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            worktrees_dir=settings.worktrees_dir,
            command_template=settings.shell_command or DEFAULT_COMMAND_TEMPLATE,
            worker_model=settings.worker_model,
            venv_source=settings.venv_source,
            worker_env=settings.worker_env,
            materialize_dirs=settings.materialize_dirs,
            rework=request.rework,
            recovery=request.recovery,
            base_ref=settings.base_ref,
            config=settings.config,
        )
    except Exception as exc:
        return _launch_exc_result(
            repo_root,
            settings,
            request,
            adapter="devin-shell",
            model=settings.worker_model,
            exc=exc,
        )
    return _record_result(request, "devin-shell", record)


def _run_claude_code_adapter(
    repo_root: Path,
    request: SessionRequest,
    sessions_dir: Path,
    settings: AdapterSettings,
) -> SessionDispatchResult:
    from .claude_code import launch_claude_worker

    try:
        prompt_text = request.prompt_path.read_text(encoding="utf-8")
    except OSError as exc:
        _emit_launch_failed(
            repo_root,
            settings,
            request,
            harness="claude-code",
            model=settings.config.worker.model if settings.config else "",
            error_class=launch_events.LAUNCH_ERR_PROMPT,
            error=str(exc),
        )
        return _result(request, adapter="claude-code", ok=False, error=str(exc))
    kwargs: dict[str, Any] = {}
    if settings.claude_command:
        kwargs["command_template"] = settings.claude_command
    if settings.tee_stream_json:
        kwargs["tee_stream_json"] = settings.tee_stream_json
    try:
        record = launch_claude_worker(
            request.issue_number,
            request.branch_name,
            prompt_text,
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            worktrees_dir=settings.worktrees_dir,
            venv_source=settings.venv_source,
            env=settings.worker_env,
            materialize_dirs=settings.materialize_dirs,
            rework=request.rework,
            recovery=request.recovery,
            base_ref=settings.base_ref,
            config=settings.config,
            **kwargs,
        )
    except Exception as exc:
        return _launch_exc_result(
            repo_root,
            settings,
            request,
            adapter="claude-code",
            model=settings.config.worker.model if settings.config else "",
            exc=exc,
        )
    return _record_result(request, "claude-code", record)


def _run_opencode_adapter(
    repo_root: Path,
    request: SessionRequest,
    sessions_dir: Path,
    settings: AdapterSettings,
) -> SessionDispatchResult:
    from .opencode_worker import launch_opencode_worker

    model = settings.config.worker.model if settings.config else ""
    try:
        prompt_text = request.prompt_path.read_text(encoding="utf-8")
    except OSError as exc:
        _emit_launch_failed(
            repo_root,
            settings,
            request,
            harness="opencode",
            model=model,
            error_class=launch_events.LAUNCH_ERR_PROMPT,
            error=str(exc),
        )
        return _result(request, adapter="opencode", ok=False, error=str(exc))
    try:
        record = launch_opencode_worker(
            request.issue_number,
            request.branch_name,
            prompt_text,
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            worktrees_dir=settings.worktrees_dir,
            venv_source=settings.venv_source,
            command_template=settings.opencode_command or None,
            worker_env=settings.worker_env,
            materialize_dirs=settings.materialize_dirs,
            rework=request.rework,
            recovery=request.recovery,
            base_ref=settings.base_ref,
            config=settings.config,
        )
    except Exception as exc:
        return _launch_exc_result(
            repo_root, settings, request, adapter="opencode", model=model, exc=exc
        )
    return _record_result(request, "opencode", record)


def _run_api_adapter(
    repo_root: Path,
    request: SessionRequest,
    sessions_dir: Path,
    settings: AdapterSettings,
) -> SessionDispatchResult:
    from .api_worker import launch_api_worker

    api_worker_config = settings.api_worker_config
    if api_worker_config is None:
        error = (
            "api adapter selected but no api_worker_config was resolved into "
            "AdapterSettings; cannot launch api worker"
        )
        _emit_launch_failed(
            repo_root,
            settings,
            request,
            harness="api",
            error_class=launch_events.LAUNCH_ERR_CONFIG,
            error=error,
        )
        return _result(request, adapter="api", ok=False, error=error)
    try:
        prompt_text = request.prompt_path.read_text(encoding="utf-8")
    except OSError as exc:
        provider = api_worker_config.providers.get(api_worker_config.provider)
        _emit_launch_failed(
            repo_root,
            settings,
            request,
            harness="api",
            model=provider.model if provider else "",
            error_class=launch_events.LAUNCH_ERR_PROMPT,
            error=str(exc),
        )
        return _result(request, adapter="api", ok=False, error=str(exc))
    kwargs: dict[str, Any] = {}
    if settings.claude_command:
        kwargs["command_template"] = settings.claude_command
    try:
        record = launch_api_worker(
            request.issue_number,
            request.branch_name,
            prompt_text,
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            api_worker_config=api_worker_config,
            worktrees_dir=settings.worktrees_dir,
            venv_source=settings.venv_source,
            worker_env=settings.worker_env,
            materialize_dirs=settings.materialize_dirs,
            rework=request.rework,
            recovery=request.recovery,
            base_ref=settings.base_ref,
            config=settings.config,
            **kwargs,
        )
    except Exception as exc:
        provider = api_worker_config.providers.get(api_worker_config.provider)
        return _launch_exc_result(
            repo_root,
            settings,
            request,
            adapter="api",
            model=provider.model if provider else "",
            exc=exc,
        )
    return _record_result(request, "api", record)


def _run_command_adapter(
    repo_root: Path,
    request: SessionRequest,
    settings: AdapterSettings,
) -> SessionDispatchResult:
    try:
        command = _render_command(settings.dispatch_command, request)
    except (KeyError, IndexError, ValueError) as exc:
        _emit_launch_failed(
            repo_root,
            settings,
            request,
            harness="command",
            error_class=launch_events.LAUNCH_ERR_RENDER,
            error=str(exc),
        )
        return _result(request, adapter="command", ok=False, error=str(exc))
    if not command:
        error = "devin.dispatch_command is required when worker.harness is command"
        _emit_launch_failed(
            repo_root,
            settings,
            request,
            harness="command",
            error_class=launch_events.LAUNCH_ERR_CONFIG,
            error=error,
        )
        return _result(request, adapter="command", ok=False, error=error)
    run = run_captured(
        command,
        cwd=repo_root,
        timeout_seconds=settings.command_timeout_seconds,
        shell=isinstance(command, str),
    )
    if not run.ok:
        _emit_launch_failed(
            repo_root,
            settings,
            request,
            harness="command",
            error_class=(
                launch_events.LAUNCH_ERR_SPAWN if run.error else launch_events.LAUNCH_ERR_EXIT
            ),
            error=run.error or "Dispatch command failed",
        )
    return _result(
        request,
        adapter="command",
        ok=run.ok,
        command=command,
        returncode=run.returncode,
        stdout=run.stdout,
        stderr=run.stderr,
        error=None if run.ok else (run.error or "Dispatch command failed"),
    )


def _render_command(
    dispatch_command: str | tuple[str, ...], request: SessionRequest
) -> str | list[str] | None:
    values = {
        "issue_number": str(request.issue_number),
        "issue_title": request.issue_title,
        "prompt_path": str(request.prompt_path),
        "branch_name": request.branch_name,
    }
    if isinstance(dispatch_command, tuple):
        command = [str(part).format(**values) for part in dispatch_command]
        return command if command else None
    text = str(dispatch_command or "").strip()
    if not text:
        return None
    if "{issue_title}" in text:
        raise ValueError(
            "devin.dispatch_command: {issue_title} is not allowed in string-form "
            "(shell) commands — use the list form, which runs without a shell"
        )
    return text.format(**values)


def _write_json(path: Path, value: Any) -> None:
    atomic_write.write_json_atomic(path, value)


def cleanup_stale_session_tmp_files(sessions_dir: Path, min_age_seconds: float = 60.0) -> int:
    if not sessions_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    for tmp_path in sessions_dir.glob("*.json.tmp"):
        try:
            stat = tmp_path.stat()
        except OSError:
            continue
        age = now - stat.st_mtime
        if age < min_age_seconds:
            continue
        try:
            tmp_path.unlink()
            removed += 1
        except OSError:
            continue
    return removed
