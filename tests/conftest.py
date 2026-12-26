from __future__ import annotations

import os
import shutil
import sys
import tempfile as _tempfile_module
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from _basetemp import shorten_windows_basetemp
from _host_fixtures import _no_real_foreman_pass_child  # noqa: F401

from charlie_work import fleet_dispatch, workflow
from charlie_work.preflight import PreflightResult

_UNSET = object()

_real_gettempdir = _tempfile_module.gettempdir


def autospec_patch(
    monkeypatch: pytest.MonkeyPatch,
    target: Any,
    name: str,
    side_effect: Callable[..., Any] | None = None,
    return_value: Any = _UNSET,
) -> Any:
    real = getattr(target, name)
    if not callable(real):
        raise TypeError(f"cannot autospec non-callable {name!r} on {target!r}")
    mock = create_autospec(real)
    if side_effect is not None:
        mock.side_effect = side_effect
    if return_value is not _UNSET:
        mock.return_value = return_value
    monkeypatch.setattr(target, name, mock)
    return mock


@pytest.fixture
def autospec() -> Callable[..., Any]:
    return autospec_patch


_ENCLOSING_REPO_CONFIG_PATH: Path | None = None

_GIT_ISOLATION_SCRATCH_DIR: Path | None = None


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    from _git_leak_guard import (
        enclosing_repo_config_path,
        install_session_git_isolation,
    )

    global _GIT_ISOLATION_SCRATCH_DIR, _ENCLOSING_REPO_CONFIG_PATH, _SHORT_BASETEMP
    _SHORT_BASETEMP = shorten_windows_basetemp(config)
    basetemp = getattr(config.option, "basetemp", None)
    _GIT_ISOLATION_SCRATCH_DIR = install_session_git_isolation(
        basetemp=Path(basetemp) if basetemp else None
    )
    _ENCLOSING_REPO_CONFIG_PATH = enclosing_repo_config_path()
    import _os_name_guard

    if not config.pluginmanager.has_plugin(_os_name_guard.PLUGIN_NAME):
        config.pluginmanager.register(_os_name_guard, _os_name_guard.PLUGIN_NAME)


def pytest_sessionfinish(session: pytest.Session) -> None:
    if _GIT_ISOLATION_SCRATCH_DIR is not None:
        shutil.rmtree(_GIT_ISOLATION_SCRATCH_DIR, ignore_errors=True)


def patch_path_replace(
    monkeypatch: pytest.MonkeyPatch,
    fake: Callable[..., Path],
    *,
    scope: Path,
) -> None:
    from charlie_work import safe_path

    real_replace = Path.replace

    def _scoped(self: Path, target: object, *args: Any, **kwargs: Any) -> Path:
        if safe_path.contains(scope, self):
            return fake(self, target, *args, **kwargs)
        return real_replace(self, target, *args, **kwargs)

    monkeypatch.setattr(Path, "replace", _scoped)


@pytest.fixture(name="patch_path_replace")
def _patch_path_replace_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., None]:
    return lambda fake, *, scope: patch_path_replace(monkeypatch, fake, scope=scope)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    from _source_anchor import enforce_source_anchor

    enforce_source_anchor(Path(__file__).resolve().parents[1])


@pytest.hookimpl(tryfirst=True, optionalhook=True)
def pytest_xdist_auto_num_workers(config: pytest.Config) -> int | None:
    from _xdist_policy import small_run_workers

    return small_run_workers(
        config.args,
        config.invocation_params.dir,
        config.invocation_params.args,
        from_command_line=config.args_source == pytest.Config.ArgsSource.ARGS,
    )


@pytest.fixture(scope="session", autouse=True)
def _kill_on_close_job() -> None:
    from _process_guard import enter_kill_on_close_job

    enter_kill_on_close_job()


@pytest.fixture(scope="session", autouse=True)
def _src_ast_mutation_guard() -> Iterator[None]:
    yield
    from _src_ast import assert_no_mutations

    assert_no_mutations()


@pytest.fixture(autouse=True)
def _no_leaked_child_processes() -> Iterator[None]:
    from _process_guard import leak_guard

    with leak_guard():
        yield


@pytest.fixture(autouse=True)
def _reap_launched_worker_pids(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from _process_guard import reap_pid, wrap_launchers

    pids: list[int] = []
    wrap_launchers(monkeypatch, pids)
    yield
    for pid in pids:
        reap_pid(pid)


@pytest.fixture(autouse=True)
def _no_real_cli_binaries(monkeypatch: pytest.MonkeyPatch) -> None:
    import charlie_work.claude_code as claude_code_module

    real_resolve = claude_code_module.resolve_cli_binary

    def _guarded(name: str) -> str:
        if Path(name).is_absolute():
            return real_resolve(name)
        resolved = real_resolve(name)
        if resolved == name and shutil.which(name) is None:
            return name
        return sys.executable

    monkeypatch.setattr(claude_code_module, "resolve_cli_binary", _guarded)


@pytest.fixture(autouse=True)
def _isolate_fleet_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(tmp_path / "fleet"))


@pytest.fixture(autouse=True)
def _isolate_host_io_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI_FLEET_HOST_IO_MANIFEST", str(tmp_path / "host-io" / "host-io.json"))


@pytest.fixture(autouse=True)
def _reset_markdown_guard_sink() -> Iterator[None]:
    from charlie_work import markdown_guard

    markdown_guard.bind_state_path(None)
    yield
    markdown_guard.bind_state_path(None)


@pytest.fixture(autouse=True)
def _isolate_git_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from _git_leak_guard import merge_ceiling_directories
    from _git_templates import GIT_CONFIG_ENV

    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", merge_ceiling_directories(tmp_path.parent))
    for key, value in GIT_CONFIG_ENV.items():
        monkeypatch.setenv(key, value)


@pytest.fixture(autouse=True)
def _redirect_temp_dir_for_touch_repo_backstop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from charlie_work import fleet_registry

    monkeypatch.setattr(fleet_registry, "_get_temp_dir", lambda: str(tmp_path / "__system_temp__"))


@pytest.fixture(autouse=True)
def _isolate_ambient_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [key for key in os.environ if key.endswith("_API_KEY")]:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_real_pr_create_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    import charlie_work.pr_create_retry as pr_create_retry_module

    monkeypatch.setattr(pr_create_retry_module, "_default_sleep", lambda seconds: None)


_SHORT_BASETEMP: Path | None = None


def pytest_unconfigure(config: pytest.Config) -> None:
    if _SHORT_BASETEMP is not None:
        shutil.rmtree(_SHORT_BASETEMP, ignore_errors=True)


@pytest.fixture(autouse=True)
def _no_real_closing_link_recheck_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    import charlie_work.closing_reference as closing_reference_module

    monkeypatch.setattr(closing_reference_module, "_default_sleep", lambda seconds: None)


@pytest.fixture(autouse=True)
def _no_real_host_load_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    import charlie_work.host_load as host_load_module

    monkeypatch.setattr(host_load_module, "list_host_processes", lambda: ((), None))


@pytest.fixture(autouse=True)
def _no_real_github_network(monkeypatch: pytest.MonkeyPatch) -> None:
    from charlie_work.github_transport import http_adapter

    def _refuse(host: str, timeout: float) -> object:
        raise AssertionError(f"real network in tests: {host}")

    monkeypatch.setattr(http_adapter, "_new_connection", _refuse)


@pytest.fixture(autouse=True)
def _no_real_opencode_go_network(monkeypatch: pytest.MonkeyPatch) -> None:
    from charlie_work import opencode_limits

    def _refuse(request: object, timeout: float) -> object:
        raise AssertionError(f"real network in tests: {getattr(request, 'full_url', request)}")

    monkeypatch.setattr(opencode_limits, "_go_api_key", lambda: None)
    monkeypatch.setattr(opencode_limits, "_open", _refuse)
    monkeypatch.setattr(opencode_limits, "_cache", None)


def _healthy_preflight(*args: object, **kwargs: object) -> PreflightResult:
    return PreflightResult(checks=())


@pytest.fixture(autouse=True)
def _default_healthy_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workflow, "run_preflight", _healthy_preflight)
    monkeypatch.setattr(fleet_dispatch, "run_preflight", _healthy_preflight)


@pytest.fixture(autouse=True)
def _no_real_boot_sync_repair(monkeypatch: pytest.MonkeyPatch) -> None:
    from charlie_work.pending_sync import BootSyncRepair

    monkeypatch.setattr(
        "charlie_work.fleet_dispatch.heal_pending_sync_at_boot",
        lambda *a, **k: BootSyncRepair(),
    )


@pytest.fixture(autouse=True)
def _no_live_self_deploy_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "charlie_work.orchestration.misc_review_verdicts.self_deploy_state_path",
        lambda: None,
    )


@pytest.fixture
def fake_host(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    import dataclasses

    from charlie_work import host as host_pkg

    def _install(**overrides: Any) -> Any:
        ports = dataclasses.replace(host_pkg.current(), **overrides)
        monkeypatch.setattr(host_pkg, "_ACTIVE", ports)
        return ports

    return _install


@pytest.fixture(autouse=True)
def _no_real_ci_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    import charlie_work.selection_wrapper as selection_wrapper

    monkeypatch.setattr(selection_wrapper, "ci_fleet_executable", lambda: None)


@pytest.fixture(autouse=True)
def _shared_repo_config_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    from _git_leak_guard import fail_on_shared_config_mutation

    config_path = _ENCLOSING_REPO_CONFIG_PATH
    if config_path is None:
        yield
        return
    before = config_path.read_bytes() if config_path.is_file() else None
    yield
    fail_on_shared_config_mutation(config_path, before, request.node.nodeid)
