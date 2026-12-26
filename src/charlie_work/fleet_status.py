from __future__ import annotations

import argparse
import threading
import time
from concurrent.futures import Future, wait
from typing import Any

from .fleet_dispatch import compute_api_worker_fleet_report
from .fleet_pause import fleet_pause_status
from .fleet_registry import RegisteredRepo, Unresolved, read_fleet_registry
from .github import GitHub
from .local_issues import github_client_for
from .paths import RepoNotFoundError, runtime_paths
from .command_result import CommandResult
from .workflow import OrchestratorApp

FLEET_STATUS_REPO_TIMEOUT_SECONDS = 90.0


def _fleet_status_repo(fut: Future[CommandResult], repo: RegisteredRepo, use_cache: bool) -> None:
    try:
        config = repo.load_config()
        if isinstance(config, Unresolved):
            if config.error is not None:
                raise config.error
            raise RepoNotFoundError(f"Repo root does not exist: {repo.repo_root}")
        paths = runtime_paths(repo.repo_root, config.runtime.state_dir)
        gh = github_client_for(repo.repo_root, config, github=GitHub, dry_run=True)
        app = OrchestratorApp(
            repo.repo_root,
            paths,
            config,
            gh,
            dry_run=True,
            fleet_dir_override=repo.fleet_dir_override,
        )
        fut.set_result(app.status(use_cache=use_cache))
    except BaseException as exc:
        fut.set_exception(exc)


def run_fleet_status(args: argparse.Namespace) -> CommandResult:
    registry = read_fleet_registry(args.fleet_dir)
    per_repo: dict[str, Any] = {}
    errors: list[dict[str, str]] = []
    stale: list[dict[str, str]] = []
    retired: list[dict[str, str]] = []

    live: dict[str, RegisteredRepo] = {}
    for repo in registry.select():
        repo_root = repo.repo_root
        repo_root_text = str(repo_root) if repo_root is not None else ""
        if repo.read_retired():
            retired.append({"repo_key": repo.key, "repo_root": repo_root_text})
            continue
        if repo_root is None or not repo_root.exists():
            stale.append({"repo_key": repo.key, "repo_root": repo_root_text})
            continue
        live[repo.key] = repo

    use_cache = not getattr(args, "no_cache", False)
    futures: dict[str, Future[CommandResult]] = {}
    for repo_key, repo in live.items():
        fut: Future[CommandResult] = Future()
        futures[repo_key] = fut
        threading.Thread(
            target=_fleet_status_repo,
            args=(fut, repo, use_cache),
            name=f"fleet-status-{repo_key}",
            daemon=True,
        ).start()

    deadline = time.monotonic() + FLEET_STATUS_REPO_TIMEOUT_SECONDS
    for repo_key, fut in futures.items():
        repo = live[repo_key]
        done, _pending = wait([fut], timeout=max(deadline - time.monotonic(), 0.0))
        if not done:
            stale.append(
                {
                    "repo_key": repo_key,
                    "repo_root": str(repo.repo_root),
                    "reason": "status_timeout",
                }
            )
            continue
        try:
            result = fut.result()
        except Exception as exc:  # noqa: BLE001 - one repo's failure is its error row
            errors.append({"repo_key": repo_key, "error": str(exc)})
        else:
            per_repo[repo_key] = result.data

    api_worker_report = compute_api_worker_fleet_report(fleet_dir_override=args.fleet_dir)

    pause = fleet_pause_status(args.fleet_dir)
    paused_note = f" [PAUSED: {pause['consequence']}]" if pause else ""
    return CommandResult(
        ok=not errors,
        message=(
            f"fleet status: {len(per_repo)} repo(s), {len(errors)} error(s), "
            f"{len(stale)} stale(s), {len(retired)} retired(s){paused_note}"
        ),
        data={
            "pause": pause,
            "repos": per_repo,
            "errors": errors,
            "stale": stale,
            "retired": retired,
            "api_worker_report": api_worker_report.to_dict()
            if api_worker_report is not None
            else None,
        },
    )
