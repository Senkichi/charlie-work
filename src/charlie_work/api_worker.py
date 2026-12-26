from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from . import launch_events
from .claude_code import ClaudeWorkerRecord, launch_claude_worker
from .config import ApiWorkerConfig, OrchestratorConfig
from .paths import runtime_paths

_SMALL_FAST_MODEL_ENV_VARS: tuple[str, ...] = (
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
)


def _provider_env(base_url: str, auth_token: str, model: str) -> dict[str, str]:
    env: dict[str, str] = {
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_AUTH_TOKEN": auth_token,
        "ANTHROPIC_MODEL": model,
    }
    for var in _SMALL_FAST_MODEL_ENV_VARS:
        env[var] = model
    return env


def _budget_exhausted_error(api_worker_config: ApiWorkerConfig, *, state_dir: Path) -> str | None:
    from datetime import UTC, datetime

    from .api_budget import budget_status, ledger_path, load_ledger

    ledger = load_ledger(ledger_path(state_dir))
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    status = budget_status(ledger, api_worker_config.budget, today)
    if status.daily_headroom and status.lifetime_headroom:
        return None
    budget = api_worker_config.budget
    parts: list[str] = []
    if not status.daily_headroom:
        parts.append(
            f"daily ${status.spent_today_usd:.2f}/${budget.max_usd_per_day:.2f} exhausted"
        )
    if not status.lifetime_headroom:
        parts.append(
            f"lifetime ${status.lifetime_spent_usd:.2f}/${budget.lifetime_usd:.2f} exhausted"
        )
    return "api worker budget exhausted: " + "; ".join(parts)


def launch_api_worker(
    issue_number: int,
    branch: str,
    prompt_text: str,
    *,
    repo_root: Path,
    sessions_dir: Path,
    api_worker_config: ApiWorkerConfig,
    worktrees_dir: Path | None = None,
    venv_source: Path | None = None,
    command_template: tuple[str, ...] | None = None,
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
    resolved_review_effort: str | None = None,
    max_turns_override: int | None = None,
) -> ClaudeWorkerRecord:
    launch_state_path = launch_events.state_path_for(repo_root, config)
    launch_role = "reviewer" if review else "worker"
    if not api_worker_config.enabled:
        return _error_record(
            issue_number,
            branch,
            sessions_dir,
            error="api_worker.enabled is false; cannot launch api worker",
            state_path=launch_state_path,
            role=launch_role,
            error_class=launch_events.LAUNCH_ERR_CONFIG,
        )
    provider_name = api_worker_config.provider
    provider = api_worker_config.providers.get(provider_name)
    if provider is None:
        return _error_record(
            issue_number,
            branch,
            sessions_dir,
            error=(
                f"api_worker.provider {provider_name!r} is not in "
                f"api_worker.providers; cannot launch api worker"
            ),
            provider=provider_name,
            state_path=launch_state_path,
            role=launch_role,
            error_class=launch_events.LAUNCH_ERR_CONFIG,
        )

    auth_token = os.environ.get(provider.api_key_env)
    if not auth_token:
        return _error_record(
            issue_number,
            branch,
            sessions_dir,
            error=(
                f"environment variable {provider.api_key_env!r} (api_key_env for "
                f"provider {provider_name!r}) is not set or empty; cannot launch "
                f"api worker"
            ),
            provider=provider_name,
            state_path=launch_state_path,
            role=launch_role,
            model=provider.model,
            error_class=launch_events.LAUNCH_ERR_CREDENTIALS,
        )

    if config is not None:
        state_root = runtime_paths(repo_root, config.runtime.state_dir).root
        budget_error = _budget_exhausted_error(api_worker_config, state_dir=state_root)
        if budget_error is not None:
            from . import layout as _layout
            from .instrumentation import log_event

            log_event(
                _layout.state_file_path(state_root),
                "api_budget_refused",
                {
                    "issue_number": issue_number,
                    "branch": branch,
                    "provider": provider_name,
                    "error": budget_error,
                },
                level="warning",
            )
            return _error_record(
                issue_number,
                branch,
                sessions_dir,
                error=budget_error,
                provider=provider_name,
                state_path=launch_state_path,
                role=launch_role,
                model=provider.model,
                error_class=launch_events.LAUNCH_ERR_BUDGET,
            )

    provider_env = _provider_env(provider.base_url, auth_token, provider.model)
    merged_env: dict[str, str] = {}
    if worker_env:
        merged_env.update({str(k): str(v) for k, v in worker_env.items()})
    merged_env.update(provider_env)

    try:
        return launch_claude_worker(
            issue_number,
            branch,
            prompt_text,
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            worktrees_dir=worktrees_dir,
            venv_source=venv_source,
            command_template=command_template,
            env=merged_env,
            materialize_dirs=materialize_dirs,
            rework=rework,
            recovery=recovery,
            base_ref=base_ref,
            review=review,
            head_sha=head_sha or None,
            review_checkouts=review_checkouts,
            legacy_review_checkouts=legacy_review_checkouts,
            resolved_review_effort=resolved_review_effort,
            max_turns_override=max_turns_override,
            tee_stream_json=True,
            config=config,
            adapter_kind="api",
            provider=provider_name,
            model_override=provider.model,
        )
    except Exception as exc:
        return _error_record(
            issue_number,
            branch,
            sessions_dir,
            error=f"api worker launch failed: {exc}",
            provider=provider_name,
            state_path=launch_state_path,
            role=launch_role,
            model=provider.model,
            error_class=launch_events.LAUNCH_ERR_INTERNAL,
        )


def _error_record(
    issue_number: int,
    branch: str,
    sessions_dir: Path,
    *,
    error: str,
    provider: str = "",
    state_path: Path | None = None,
    role: str = "worker",
    model: str = "",
    error_class: str = launch_events.LAUNCH_ERR_INTERNAL,
) -> ClaudeWorkerRecord:
    from .claude_code import _error_record as _claude_error_record

    record = _claude_error_record(
        issue_number=issue_number,
        branch=branch,
        worktree_path="",
        prompt_path="",
        command=(),
        log_path=str(sessions_dir / f"issue-{issue_number}.claude.log"),
        error=error,
        adapter_kind="api",
        provider=provider,
        state_path=state_path,
        role=role,
        model=model,
        error_class=error_class,
    )
    from .claude_code import _write_record

    sessions_dir.mkdir(parents=True, exist_ok=True)
    return _write_record(sessions_dir, record)


__all__ = ["launch_api_worker"]
