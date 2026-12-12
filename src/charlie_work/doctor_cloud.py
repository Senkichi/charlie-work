"""Doctor checks for the claude-cloud harness: its CLI, its billing posture and its cloud task.

Lives outside ``doctor`` because ``doctor.py`` is over the module cap and
pinned by the file-size ratchet (see ``doctor_local_backend``).

No check here starts a session: a fire of the repo's cloud task would. The
token's value is never read into a message, a log or a command line; the task
check only asks whether the variable that holds it reaches a child process.
"""

from __future__ import annotations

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


def _probe_cloud(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    _probe_cloud_cli(add, repo_root, config)
    _check_cloud_billing(add, os.environ)
    _check_cloud_task(add, repo_root, config)


def _probe_cloud_cli(add: Any, repo_root: Path, config: OrchestratorConfig) -> None:
    from .claude_code import probe_claude

    command = config.cloud.command or ("claude",)
    probe = probe_claude(repo_root, command=(*command, "--version"))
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
