from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .config import ApiWorkerConfig, OrchestratorConfig
from .harnesses import REVIEWER_HARNESSES


def _wf() -> Any:
    import charlie_work.workflow as wf

    return wf


def _launch_review_claude_code(
    *,
    pr_number: int,
    branch: str,
    prompt_path: Path,
    prompt_text: str,
    head_sha: str,
    repo_root: Path,
    reviews_dir: Path,
    review_checkouts: Path | None,
    legacy_review_checkouts: Path | None,
    config: OrchestratorConfig,
    worker_env: dict[str, str],
    materialize_dirs: tuple[str, ...],
    resolved_review_effort: str | None,
    max_turns_override: int | None,
    model_override: str | None,
    api_worker_config: ApiWorkerConfig | None,
) -> Any:
    return _wf().launch_claude_worker(
        issue_number=pr_number,
        branch=branch,
        prompt_text=prompt_text,
        repo_root=repo_root,
        sessions_dir=reviews_dir,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
        config=config,
        env=worker_env,
        materialize_dirs=materialize_dirs,
        review=True,
        head_sha=head_sha,
        tee_stream_json=True,
        resolved_review_effort=resolved_review_effort,
        max_turns_override=max_turns_override,
        model_override=model_override,
    )


def _launch_review_devin_shell(
    *,
    pr_number: int,
    branch: str,
    prompt_path: Path,
    prompt_text: str,
    head_sha: str,
    repo_root: Path,
    reviews_dir: Path,
    review_checkouts: Path | None,
    legacy_review_checkouts: Path | None,
    config: OrchestratorConfig,
    worker_env: dict[str, str],
    materialize_dirs: tuple[str, ...],
    resolved_review_effort: str | None,
    max_turns_override: int | None,
    model_override: str | None,
    api_worker_config: ApiWorkerConfig | None,
) -> Any:
    return _wf().launch_devin_session(
        pr_number,
        branch,
        prompt_path,
        repo_root=repo_root,
        sessions_dir=reviews_dir,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
        config=config,
        worker_env=worker_env,
        materialize_dirs=materialize_dirs,
        review=True,
        head_sha=head_sha,
        worker_model=model_override or "",
    )


def _launch_review_api(
    *,
    pr_number: int,
    branch: str,
    prompt_path: Path,
    prompt_text: str,
    head_sha: str,
    repo_root: Path,
    reviews_dir: Path,
    review_checkouts: Path | None,
    legacy_review_checkouts: Path | None,
    config: OrchestratorConfig,
    worker_env: dict[str, str],
    materialize_dirs: tuple[str, ...],
    resolved_review_effort: str | None,
    max_turns_override: int | None,
    model_override: str | None,
    api_worker_config: ApiWorkerConfig | None,
) -> Any:
    assert api_worker_config is not None
    return _wf().launch_api_worker(
        pr_number,
        branch,
        prompt_text,
        repo_root=repo_root,
        sessions_dir=reviews_dir,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
        api_worker_config=api_worker_config,
        worker_env=worker_env,
        materialize_dirs=materialize_dirs,
        review=True,
        head_sha=head_sha,
        resolved_review_effort=resolved_review_effort,
        max_turns_override=max_turns_override,
        config=config,
    )


def _launch_review_opencode(
    *,
    pr_number: int,
    branch: str,
    prompt_path: Path,
    prompt_text: str,
    head_sha: str,
    repo_root: Path,
    reviews_dir: Path,
    review_checkouts: Path | None,
    legacy_review_checkouts: Path | None,
    config: OrchestratorConfig,
    worker_env: dict[str, str],
    materialize_dirs: tuple[str, ...],
    resolved_review_effort: str | None,
    max_turns_override: int | None,
    model_override: str | None,
    api_worker_config: ApiWorkerConfig | None,
) -> Any:
    return _wf().launch_opencode_worker(
        pr_number,
        branch,
        prompt_text,
        repo_root=repo_root,
        sessions_dir=reviews_dir,
        review_checkouts=review_checkouts,
        legacy_review_checkouts=legacy_review_checkouts,
        command_template=None,
        worker_env=worker_env,
        materialize_dirs=materialize_dirs,
        review=True,
        head_sha=head_sha,
        model_override=model_override,
        resolved_review_effort=resolved_review_effort,
        config=config,
    )


_REVIEW_LAUNCHERS: dict[str, Callable[..., Any]] = {
    "claude-code": _launch_review_claude_code,
    "devin-shell": _launch_review_devin_shell,
    "api": _launch_review_api,
    "opencode": _launch_review_opencode,
}

assert set(_REVIEW_LAUNCHERS) == REVIEWER_HARNESSES, (
    "review_launch._REVIEW_LAUNCHERS must launch exactly the harnesses "
    "harnesses.REVIEWER_HARNESSES declares review-capable -- keep both in sync"
)
