"""Shared helpers for the fleet-registry test modules.

Hoisted verbatim out of ``tests/test_fleet_dir_flag_registry.py`` (issue
#3344) when ``tests/test_fleet_registry_non_mapping_repos.py`` needed to
drive the same registry-reading ``fleet`` subcommands -- the
``tests/_*.py`` hoisted-fixture convention is the sanctioned import target
for shared test helpers (see ``tests/test_zero_cross_test_import_guard.py``).
"""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from charlie_work import cli
from charlie_work.config import OrchestratorConfig


def _run(fleet_command: str, fleet_dir_override: str | None):
    """Run one ``fleet`` subcommand through the real parser and runner,
    stubbing each per-repo status to a fixed result.
    """
    if fleet_command == "status":
        module, name = "charlie_work.fleet_status", "run_fleet_status"
    elif fleet_command == "review-queue":
        module, name = "charlie_work.cli", "run_fleet_review_queue"
    elif fleet_command == "operator-queue":
        module, name = "charlie_work.cli", "run_fleet_operator_queue"
    else:  # pragma: no cover - guarded by _REGISTRY_READERS
        pytest.fail(f"unhandled registry-reading fleet subcommand: {fleet_command}")
    runner = getattr(__import__(module, fromlist=[name]), name)

    argv = ["fleet", fleet_command]
    if fleet_dir_override is not None:
        argv = ["--fleet-dir", fleet_dir_override, *argv]
    args = cli.build_parser().parse_args(argv)

    app_cls = MagicMock()
    app_cls.return_value = MagicMock(
        status=MagicMock(return_value=MagicMock(ok=True, data={"ready_issue_count": 0})),
        review_queue=MagicMock(return_value=MagicMock(ok=True, data={"entries": []})),
        operator_queue=MagicMock(return_value=MagicMock(ok=True, data={"entries": []})),
    )

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "charlie_work.registered_repos.load_layered_config",
                return_value=OrchestratorConfig(),
            )
        )
        for patcher in (
            patch(f"{module}.runtime_paths", return_value=MagicMock()),
            patch(f"{module}.github_client_for", return_value=MagicMock()),
            patch(f"{module}.GitHub"),
            patch(f"{module}.OrchestratorApp", app_cls),
        ):
            stack.enter_context(patcher)
        if fleet_command == "status":
            patch_fleet_report = patch(
                "charlie_work.fleet_status.compute_api_worker_fleet_report",
                return_value=None,
            )
            stack.enter_context(patch_fleet_report)
        result = runner(args)
    return result
