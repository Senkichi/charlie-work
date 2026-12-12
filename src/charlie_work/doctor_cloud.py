"""Doctor checks for the claude-cloud harness: its CLI, billing posture, cloud task and exposure.

Lives outside ``doctor`` because ``doctor.py`` is over the module cap and
pinned by the file-size ratchet (see ``doctor_local_backend``).

No check here starts a session: a fire of the repo's cloud task would. The
token's value is never read into a message, a log or a command line; the task
check only asks whether the variable that holds it reaches a child process.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .cloud_session.billing import BILLING_ENV, is_billing_variable, subscription_env
from .config import OrchestratorConfig
from .subprocess_runner import resolve_cli_binary, run_captured

CLOUD_HARNESS = "claude-cloud"

# The variable's name travels as argv[1], so config text is never part of the code.
_TOKEN_REACH_CODE = "import os, sys; sys.exit(0 if os.environ.get(sys.argv[1]) else 1)"

# A secret-store prefix decrypts or reads a store before it runs the command.
_TOKEN_PROBE_TIMEOUT_SECONDS = 30

_CLI_PROBE_TIMEOUT_SECONDS = 15
_VISIBILITY_TIMEOUT_SECONDS = 30


def _probe_cloud(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    _probe_cloud_cli(add, repo_root, config)
    _check_cloud_billing(add, os.environ)
    _check_cloud_task(add, repo_root, config)
    _check_token_exposure(add, config)
    _check_repo_visibility(add, repo_root, config)


def _probe_cloud_cli(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    """Run ``<command> --version`` in the environment cloud commands get (no billing variable).

    The harness's CLI calls all run under ``subscription_env``; probing under the
    daemon's own environment could pass on an API key the real call never sees.
    argv[0] resolves as ``probe_claude`` resolves it, so an npm ``.cmd`` shim is found.
    """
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
    """Fail when a pay-per-use variable is in ``environ``.

    ``billing.subscription_env`` removes those variables from every cloud
    command, so a set one cannot bill an API key. It is still a failure: it
    shows the daemon was started under pay-per-use credentials.
    """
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
    """Check that the repo has a cloud task and that its token variable reaches the watcher.

    An empty trigger id is the valid "not set up" state, so it is a warning.
    The reach test runs ``<launch_prefix> <python> -c ...`` in the environment
    the watcher gets, and only the exit code is read: neither stream of the
    child is shown, since a secret-store wrapper's output is not this check's
    to relay.
    """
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
    # argv[0] is resolved as the watcher launch resolves it, so a prefix that
    # is a .cmd shim behaves the same here.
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
    """Fail when the token variable can only come from the daemon's own environment.

    With no ``launch_prefix`` nothing supplies the variable to the watcher, so it
    would have to be in the daemon's environment, and every local worker the daemon
    starts would inherit it. The fleet therefore gives claude-cloud a cap of 0
    (``fleet_harness_caps.effective_harness_caps``) until a prefix supplies it.
    Skipped while the repo has no task or no token variable.
    """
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


def _repo_visibility(repo_root: Path) -> str | None:
    """The repo's visibility as ``gh`` reports it (``PUBLIC``, ``PRIVATE``, ``INTERNAL``).

    ``None`` when ``gh`` cannot run, times out, or answers something that is not a
    visibility string.
    """
    result = run_captured(
        ["gh", "repo", "view", "--json", "visibility"],
        cwd=repo_root,
        timeout_seconds=_VISIBILITY_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return None
    visibility = payload.get("visibility") if isinstance(payload, dict) else None
    return (
        visibility.strip().upper() if isinstance(visibility, str) and visibility.strip() else None
    )


def _check_repo_visibility(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    """Warn when the repo with a cloud task is public, or when that cannot be told.

    The watcher publishes the worker prompt on a prompt branch of ``origin``, so on
    a public repo anyone can read it. Cloud workers are for private repos; a public
    one needs the operator's approval. Skipped while the repo has no task.
    """
    if not config.cloud.trigger_id.strip():
        return
    name = "claude cloud repo visibility"
    visibility = _repo_visibility(repo_root)
    if visibility is None:
        add(
            name,
            False,
            "could not read the repo's visibility from gh; cloud workers are for private repos",
            severity="warning",
        )
    elif visibility == "PUBLIC":
        add(
            name,
            False,
            "the repo is public and the watcher publishes the worker prompt on a prompt "
            "branch of origin; cloud workers are for private repos, so a public repo "
            "needs the operator's approval",
            severity="warning",
        )
    else:
        add(name, True, f"the repo is {visibility.lower()}")
