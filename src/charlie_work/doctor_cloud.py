from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .cloud_session.billing import BILLING_ENV, is_billing_variable, subscription_env
from .cloud_session.visibility import PUBLIC, repo_visibility
from .config import OrchestratorConfig
from .subprocess_runner import resolve_cli_binary, run_captured

CLOUD_HARNESS = "claude-cloud"

_TOKEN_REACH_CODE = "import os, sys; sys.exit(0 if os.environ.get(sys.argv[1]) else 1)"

_TOKEN_PROBE_TIMEOUT_SECONDS = 30

_CLI_PROBE_TIMEOUT_SECONDS = 15


def _probe_cloud(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    _probe_cloud_cli(add, repo_root, config)
    _check_cloud_billing(add, os.environ)
    _check_cloud_task(add, repo_root, config)
    _check_token_exposure(add, config)
    _check_repo_visibility(add, repo_root, config)


def _probe_cloud_cli(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    command = config.cloud.command or ("claude",)
    argv = [resolve_cli_binary(command[0]), *command[1:], "--version"]
    probe = run_captured(
        argv,
        cwd=repo_root,
        timeout_seconds=_CLI_PROBE_TIMEOUT_SECONDS,
        base_env=subscription_env(os.environ),
    )
    add(
        "claude cloud CLI probe",
        probe.ok,
        (probe.stdout.strip() or "ok") if probe.ok else (probe.error or probe.stderr.strip()),
    )


def _check_cloud_billing(add: Any, environ: Mapping[str, str]) -> None:
    names = " or ".join(BILLING_ENV)
    if any(is_billing_variable(key) for key in environ):
        add(
            "claude cloud billing",
            False,
            f"{names} is set in the daemon environment; "
            "cloud sessions must run on the subscription login",
        )
        return
    add(
        "claude cloud billing",
        True,
        f"neither {' nor '.join(BILLING_ENV)} is set in the daemon environment",
    )


def _check_cloud_task(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    name = "claude cloud task"
    cloud = config.cloud
    if not cloud.trigger_id.strip():
        add(
            name,
            False,
            "cloud.trigger_id is empty: claude-cloud is inactive for this repo",
            severity="warning",
        )
        return
    if not cloud.fire_token_env:
        add(name, False, "cloud.fire_token_env is empty")
        return
    argv = [
        *cloud.launch_prefix,
        sys.executable,
        "-P",
        "-c",
        _TOKEN_REACH_CODE,
        cloud.fire_token_env,
    ]
    argv[0] = resolve_cli_binary(argv[0])
    result = run_captured(
        argv,
        cwd=repo_root,
        timeout_seconds=_TOKEN_PROBE_TIMEOUT_SECONDS,
        base_env=subscription_env({**os.environ, **cloud.worker_env}),
    )
    if result.returncode == 0:
        add(name, True, f"the fire token variable {cloud.fire_token_env} reaches the watcher")
        return
    detail = f"the fire token variable {cloud.fire_token_env} does not reach the watcher"
    if result.returncode is None and result.error:
        detail = f"{detail} ({result.error})"
    add(name, False, detail)


def _check_token_exposure(add: Any, config: OrchestratorConfig) -> None:
    cloud = config.cloud
    name = "claude cloud token exposure"
    token_env = cloud.fire_token_env.strip()
    if not (cloud.trigger_id.strip() and token_env):
        return
    if cloud.has_launch_wrapper:
        add(name, True, "cloud.launch_prefix supplies the token variable to the watcher alone")
        return
    add(
        name,
        False,
        f"cloud.fire_token_env is {token_env} but cloud.launch_prefix is empty, so claude-cloud "
        "is disabled: the token would have to be in the daemon's environment, which every "
        "local worker inherits; set launch_prefix to a secret-store wrapper that supplies "
        "it to the watcher alone",
    )


def _check_repo_visibility(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    if not config.cloud.trigger_id.strip():
        return
    name = "claude cloud repo visibility"
    visibility = repo_visibility(repo_root)
    if visibility is None:
        add(
            name,
            False,
            "could not read the repo's visibility from gh; cloud workers are for private repos",
            severity="warning",
        )
    elif visibility == PUBLIC and config.cloud.allow_public_repo:
        add(name, True, "the repo is public; cloud.allow_public_repo lets the watcher publish")
    elif visibility == PUBLIC:
        add(
            name,
            False,
            "the repo is public and the watcher publishes the worker prompt on a prompt "
            "branch of origin; cloud workers are for private repos, so the watcher refuses "
            "to start until the operator approves with cloud.allow_public_repo",
        )
    else:
        add(name, True, f"the repo is {visibility.lower()}")
