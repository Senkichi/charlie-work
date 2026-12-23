from __future__ import annotations

import json
import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import launch_events
from .atomic_write import write_text_atomic
from .claude_code import (
    ClaudeWorkerRecord,
    _error_record,
    _log_path,
    _write_record,
    launch_claude_worker,
)
from .config import OrchestratorConfig
from . import opencode_review_policy
from .opencode_log import opencode_data_dir
from .opencode_review_policy import (  # noqa: F401  (deliberate re-export)
    _AUTH_CONTENT_ENV,
    _REVIEWER_CONFIG,
    _REVIEW_ENV_STRIP,
    _REVIEW_ENV_STRIP_PREFIXES,
)

DEFAULT_COMMAND_TEMPLATE: tuple[str, ...] = (
    "opencode",
    "run",
    "--auto",
    "--standalone",
    "--format",
    "json",
    "--print-logs",
    "--log-level",
    "warn",
)

_WORKER_CONFIG: dict[str, Any] = {
    "$schema": "https://opencode.ai/config.json",
    "permission": {"*": "allow"},
    "autoupdate": False,
    "share": "disabled",
    "snapshot": False,
}


_WORKER_ENV: dict[str, str] = {
    "OPENCODE_CONFIG_CONTENT": json.dumps(_WORKER_CONFIG, separators=(",", ":")),
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
    "OPENCODE_DISABLE_LSP_DOWNLOAD": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT": "1",
    "OPENCODE_DISABLE_CLAUDE_CODE": "1",
    "OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS": "1800000",
}


def _host_auth_path(environ: Mapping[str, str]) -> Path:
    data_home = environ.get("XDG_DATA_HOME")
    base = Path(data_home) if data_home else Path.home() / ".local" / "share"
    return base / "opencode" / "auth.json"


def _scoped_auth_content(auth_path: Path, provider: str) -> str | None:
    try:
        entries = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(entries, dict) or provider not in entries:
        return None
    return json.dumps({provider: entries[provider]}, separators=(",", ":"))


def _scope_auth_json(text: str, provider: str) -> str | None:
    try:
        entries = json.loads(text)
    except ValueError:
        return None
    if not isinstance(entries, dict):
        return None
    return json.dumps(
        {provider: entries[provider]} if provider in entries else {},
        separators=(",", ":"),
    )


def resolve_scoped_auth(
    worker_env: Mapping[str, str] | None,
    environ: Mapping[str, str],
    provider: str,
) -> str | None:
    for source in (*([worker_env or {}]), environ):
        for key, value in source.items():
            if key.upper() == _AUTH_CONTENT_ENV:
                scoped = _scope_auth_json(value, provider)
                if scoped is not None:
                    return scoped
    return _scoped_auth_content(_host_auth_path(environ), provider)


def seed_auth_file(data_dir: Path, scoped_auth: str | None) -> Path | None:
    if not scoped_auth:
        return None
    auth_file = data_dir / "opencode" / "auth.json"
    try:
        auth_file.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(auth_file, scoped_auth, encoding="utf-8")
    except OSError:
        return None
    return auth_file


def worker_env_for(
    issue_number: int,
    sessions_dir: Path,
    worker_env: Mapping[str, str] | None = None,
    environ: Mapping[str, str] | None = None,
    *,
    provider: str = "opencode-go",
    review: bool = False,
) -> dict[str, str]:
    environ = os.environ if environ is None else environ
    env = {
        **_WORKER_ENV,
        "XDG_DATA_HOME": str(opencode_data_dir(sessions_dir, issue_number)),
    }
    scoped_auth = resolve_scoped_auth(worker_env, environ, provider)
    if scoped_auth is not None:
        env[_AUTH_CONTENT_ENV] = scoped_auth
    env = {**env, **(worker_env or {})}
    if review:
        opencode_review_policy.apply_review_env_pins(
            env,
            base_pins=_WORKER_ENV,
            data_dir=opencode_data_dir(sessions_dir, issue_number),
            scoped_auth=scoped_auth,
        )
    return env


def sanitize_review_command_template(command: tuple[str, ...]) -> tuple[str, ...]:
    command = _strip_flag(command, "--agent", "--session", "-s", "--server")
    out: list[str] = []
    standalone = ("--continue", "--fork", "--worktree", "-c", "-w")
    skip_next_if_flagless = False
    for token in command:
        if skip_next_if_flagless:
            skip_next_if_flagless = False
            if not token.startswith("-"):
                continue
        if token in standalone or any(token.startswith(f"{flag}=") for flag in standalone):
            if token in ("--worktree", "-w"):
                skip_next_if_flagless = True
            continue
        out.append(token)
    if "--standalone" not in out:
        out.append("--standalone")
    return tuple(out)


def resolve_model(model: str, provider: str) -> str:
    model = model.strip()
    if not model or "/" in model or not provider:
        return model
    return f"{provider}/{model}"


def _strip_flag(command: tuple[str, ...], *flags: str) -> tuple[str, ...]:
    out: list[str] = []
    skip_next = False
    for token in command:
        if skip_next:
            skip_next = False
            continue
        if token in flags:
            skip_next = True
            continue
        if any(token.startswith(f"{flag}=") for flag in flags):
            continue
        out.append(token)
    return tuple(out)


def pin_flags(command: tuple[str, ...], model: str, variant: str) -> tuple[str, ...]:
    pinned = _strip_flag(command, "--model", "-m", "--variant") + (
        ("--model", f"{model}#{variant}") if variant and "#" not in model else ("--model", model)
    )
    return pinned


def launch_opencode_worker(
    issue_number: int,
    branch: str,
    prompt_text: str,
    *,
    repo_root: Path,
    sessions_dir: Path,
    worktrees_dir: Path | None = None,
    venv_source: Path | None = None,
    command_template: tuple[str, ...] | None = None,
    worker_env: dict[str, str] | None = None,
    materialize_dirs: tuple[str, ...] = (),
    rework: bool = False,
    review: bool = False,
    head_sha: str | None = None,
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
    recovery: dict[str, Any] | None = None,
    base_ref: str = "",
    model_override: str | None = None,
    resolved_review_effort: str | None = None,
    config: OrchestratorConfig | None = None,
) -> ClaudeWorkerRecord:
    resolved_config = config or OrchestratorConfig()
    opencode = resolved_config.opencode
    model = resolve_model(
        model_override if model_override is not None else resolved_config.worker.model,
        opencode.provider,
    )
    launch_role = "reviewer" if review else "worker"
    if not model:
        record = _error_record(
            issue_number=issue_number,
            branch=branch,
            worktree_path="",
            prompt_path="",
            command=(),
            log_path=str(_log_path(sessions_dir, issue_number, review=review)),
            error=f"opencode {launch_role} launch refused: {launch_role}.model is empty "
            "(no ambient-model fallback)",
            adapter_kind="opencode",
            state_path=launch_events.state_path_for(repo_root, resolved_config),
            role=launch_role,
            error_class=launch_events.LAUNCH_ERR_CONFIG,
        )
        sessions_dir.mkdir(parents=True, exist_ok=True)
        return _write_record(sessions_dir, record)
    provider = model.split("/", 1)[0]
    data_dir = opencode_data_dir(sessions_dir, issue_number)
    shutil.rmtree(data_dir, ignore_errors=True)
    environ = os.environ
    seed_auth_file(data_dir, resolve_scoped_auth(worker_env, environ, provider))
    env = worker_env_for(issue_number, sessions_dir, worker_env, provider=provider, review=review)
    template = command_template or opencode.command or DEFAULT_COMMAND_TEMPLATE
    if review:
        template = sanitize_review_command_template(template)
    variant = (resolved_review_effort or "") if review else ""
    variant = variant or opencode.variant
    return launch_claude_worker(
        issue_number,
        branch,
        prompt_text,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        worktrees_dir=worktrees_dir,
        venv_source=venv_source,
        command_template=template,
        env=env,
        materialize_dirs=materialize_dirs,
        rework=rework,
        review=review,
        head_sha=head_sha,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
        recovery=recovery,
        base_ref=base_ref,
        config=resolved_config,
        adapter_kind="opencode",
        provider=provider,
        cli_pins=lambda command: pin_flags(command, model, variant),
    )
