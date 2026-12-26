"""ci_fleet's provisioning hand-offs can mint runner tokens; allocation cannot.

ci_fleet mints a runner registration token (``provision_runner``) and a remove
token (``scale_down_idle_runners`` -> ``gracefully_remove_runner``) by calling
``gh.run(["api", "-X", "POST", <route>], json_output=True)`` on the client
charlie-work hands it. The shared gh-argv table refuses both, so every
provisioning hand-off site must pass a ``ProvisioningGitHubClient`` that accepts
exactly those two routes, and no other hand-off site may receive one.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import MagicMock

import pytest
from ci_fleet.charlie_work_adapter import ScaleAction
from ci_fleet.github import GitHubError
from ci_fleet.runners import ScaleDecision, _mint_registration_token, mint_remove_token

from _fake_transport import FakeAdapter, failure, make_github, ok, sent
from _src_ast import parsed, source_files
from charlie_work import cli, fleet_dispatch, runners_pool_command
from charlie_work import runners_provision_allocate_command
from charlie_work.config import OrchestratorConfig, RunnerAllocationConfig, RunnerScalingConfig
from charlie_work.github_transport.outcome import FailureKind

_REG = "repos/{owner}/{repo}/actions/runners/registration-token"
_RM = "repos/{owner}/{repo}/actions/runners/remove-token"
_SRC = Path(__file__).resolve().parents[1] / "src" / "charlie_work"

# callee -> index of the positional client argument ci_fleet mints through.
_MINTING_CALLEES = {
    "provision_runner": 0,
    "scale_down_idle_runners": 2,
    "gracefully_remove_runner": 1,
    "mint_remove_token": 0,
    "_mint_registration_token": 0,
}
_EXPECTED_MINTING_SITES = {
    ("fleet_dispatch.py", "_run_fleet_autoscale_prologue", "provision_runner"),
    ("fleet_dispatch.py", "_run_fleet_autoscale_prologue", "scale_down_idle_runners"),
    ("runners_pool_command.py", "run_runners_scale_down", "scale_down_idle_runners"),
    ("runners_pool_command.py", "run_runners_autoscale", "provision_runner"),
    ("runners_pool_command.py", "run_runners_autoscale", "scale_down_idle_runners"),
    ("runners_provision_allocate_command.py", "run_runners_provision", "provision_runner"),
}


def _config(tmp_path: Path) -> OrchestratorConfig:
    return OrchestratorConfig(
        runner_scaling=RunnerScalingConfig(enabled=True, managed_root=str(tmp_path)),
        runner_allocation=RunnerAllocationConfig(),
    )


def _decision(action: ScaleAction) -> Callable[..., ScaleDecision]:
    return lambda *a, **k: ScaleDecision(action=action, count=1, reason="test")


def _capture_provision(captured: list[Any]) -> Callable[..., Any]:
    def provision(*args: Any, **kwargs: Any) -> Any:
        captured.append(args[0])
        return MagicMock(ok=True, runner_name="r-1", runner_dir=None)

    return provision


def _capture_scale_down(captured: list[Any]) -> Callable[..., Any]:
    def scale_down(*args: Any, **kwargs: Any) -> tuple[int, list[str]]:
        captured.append(args[2])
        return 0, []

    return scale_down


def _cli_context(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gh: Any) -> argparse.Namespace:
    ctx = SimpleNamespace(gh=gh, config=_config(tmp_path), paths=SimpleNamespace(root=tmp_path))
    monkeypatch.setattr(cli, "bootstrap_command", lambda *a, **k: ctx)
    monkeypatch.setattr("ci_fleet.charlie_work_adapter.record_scale_event", lambda *a, **k: None)
    return argparse.Namespace(dry_run=False, fleet_wide=False, fleet_dir=None, repo=None)


def _prologue(action: ScaleAction) -> Callable[..., list[Any]]:
    def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gh: Any) -> list[Any]:
        captured: list[Any] = []
        repo = tmp_path / "repo"
        repo.mkdir(exist_ok=True)
        patches: dict[str, Any] = {
            "_load_registry": lambda *a, **k: {"repos": {"o/r": {"repo_root": str(repo)}}},
            "load_layered_config": lambda *a, **k: _config(tmp_path),
            "runtime_paths": lambda *a, **k: SimpleNamespace(root=tmp_path),
            "GitHub": lambda *a, **k: gh,
            "count_fleet_runners": lambda *a, **k: (1, 0, []),
            "observe_runner_pool": lambda *a, **k: MagicMock(busy_runners=0),
            "is_in_cooldown": lambda *a, **k: False,
            "is_pool_idle_for_minutes": lambda *a, **k: True,
            "decide_autoscale": _decision(action),
            "provision_runner": _capture_provision(captured),
            "scale_down_idle_runners": _capture_scale_down(captured),
            "record_scale_event": lambda *a, **k: None,
        }
        for name, value in patches.items():
            if name == "load_layered_config":
                monkeypatch.setattr("charlie_work.registered_repos.load_layered_config", value)
            else:
                monkeypatch.setattr(fleet_dispatch, name, value)
        global_config = SimpleNamespace(
            runners=SimpleNamespace(fleet_autoscale_prologue=True),
            runner_scaling=SimpleNamespace(enabled=True),
        )
        fleet_dispatch._run_fleet_autoscale_prologue(str(tmp_path / "fleet"), global_config, False)
        return captured

    return run


def _pool_scale_down(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gh: Any) -> list[Any]:
    captured: list[Any] = []
    args = _cli_context(monkeypatch, tmp_path, gh)
    monkeypatch.setattr(
        runners_pool_command, "scale_down_idle_runners", _capture_scale_down(captured)
    )
    runners_pool_command.run_runners_scale_down(args)
    return captured


def _pool_autoscale(action: ScaleAction) -> Callable[..., list[Any]]:
    def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gh: Any) -> list[Any]:
        captured: list[Any] = []
        args = _cli_context(monkeypatch, tmp_path, gh)
        monkeypatch.setattr(
            runners_pool_command, "observe_runner_pool", lambda *a, **k: MagicMock(busy_runners=0)
        )
        monkeypatch.setattr(runners_pool_command, "is_in_cooldown", lambda *a, **k: False)
        monkeypatch.setattr(runners_pool_command, "is_pool_idle_for_minutes", lambda *a, **k: True)
        monkeypatch.setattr(runners_pool_command, "decide_autoscale", _decision(action))
        monkeypatch.setattr(
            runners_pool_command, "scale_down_idle_runners", _capture_scale_down(captured)
        )
        monkeypatch.setattr(
            "ci_fleet.charlie_work_adapter.provision_runner", _capture_provision(captured)
        )
        runners_pool_command.run_runners_autoscale(args)
        return captured

    return run


def _provision_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gh: Any) -> list[Any]:
    captured: list[Any] = []
    args = _cli_context(monkeypatch, tmp_path, gh)
    module = runners_provision_allocate_command
    monkeypatch.setattr(module, "observe_runner_pool", lambda *a, **k: MagicMock(busy_runners=0))
    monkeypatch.setattr(module, "is_in_cooldown", lambda *a, **k: False)
    monkeypatch.setattr(module, "decide_autoscale", _decision(ScaleAction.UP))
    monkeypatch.setattr(
        "ci_fleet.charlie_work_adapter.provision_runner", _capture_provision(captured)
    )
    module.run_runners_provision(args)
    return captured


# (site, how to drive it, which token ci_fleet mints there)
_SITES = [
    ("prologue-up", _prologue(ScaleAction.UP), "registration"),
    ("prologue-down", _prologue(ScaleAction.DOWN), "remove"),
    ("runners-scale-down", _pool_scale_down, "remove"),
    ("runners-autoscale-up", _pool_autoscale(ScaleAction.UP), "registration"),
    ("runners-autoscale-down", _pool_autoscale(ScaleAction.DOWN), "remove"),
    ("runners-provision", _provision_command, "registration"),
]


def _handed_client(
    site: Callable[..., list[Any]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gh: Any
) -> Any:
    captured = site(monkeypatch, tmp_path, gh)
    assert len(captured) == 1, captured
    return captured[0]


def _mint(client: Any, which: str) -> Any:
    if which == "registration":
        return _mint_registration_token(client)
    return mint_remove_token(client)


@pytest.mark.parametrize(("name", "site", "which"), _SITES, ids=[s[0] for s in _SITES])
def test_provisioning_site_hands_ci_fleet_a_client_that_mints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, site: Any, which: str
) -> None:
    gh, http, _ = make_github(
        tmp_path, http=FakeAdapter("http", [ok({"token": "minted"}, status=201)])
    )
    client = _handed_client(site, monkeypatch, tmp_path, gh)

    assert dataclasses.is_dataclass(client), (name, type(client))
    assert type(client).__dataclass_params__.frozen is True, name  # type: ignore[attr-defined]
    result = _mint(client, which)

    if which == "registration":
        assert result == {"token": "minted"}, name
        assert [(m, r) for m, r, _ in sent(http)] == [("POST", _REG)], name
    else:
        assert result == (True, "minted"), name
        assert [(m, r) for m, r, _ in sent(http)] == [("POST", _RM)], name


def test_minting_client_suppresses_both_mints_under_dry_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh, http, _ = make_github(tmp_path, dry_run=True)
    client = _handed_client(_provision_command, monkeypatch, tmp_path, gh)

    assert _mint_registration_token(client) is None
    assert mint_remove_token(client)[0] is False
    assert http.calls == []


def test_minting_client_never_resends_a_mint_after_a_post_send_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    http = FakeAdapter(
        "http", [failure(FailureKind.TIMEOUT, "i/o timeout"), ok({"token": "second"})]
    )
    gh, _, _ = make_github(tmp_path, http=http)
    client = _handed_client(_pool_scale_down, monkeypatch, tmp_path, gh)

    minted, message = mint_remove_token(client)

    assert minted is False
    assert "i/o timeout" in message
    assert [(m, r) for m, r, _ in sent(http)] == [("POST", _RM)]


def test_minted_token_is_not_cached_logged_or_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "tok-NEVER-PERSISTED-4711"
    state = tmp_path / "state"
    state.mkdir()
    gh, _, _ = make_github(state, http=FakeAdapter("http", [ok({"token": secret}, status=201)]))
    client = _handed_client(_provision_command, monkeypatch, tmp_path, gh)

    with caplog.at_level("DEBUG"):
        assert _mint_registration_token(client) == {"token": secret}

    assert secret not in caplog.text
    assert secret not in repr(gh._list_cache)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert secret.encode() not in path.read_bytes(), path


def test_minting_client_relays_reads_and_refuses_every_other_post(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [ok({"runners": []})]))
    client = _handed_client(_provision_command, monkeypatch, tmp_path, gh)

    assert client.run(["api", "repos/{owner}/{repo}/actions/runners"], json_output=True) == {
        "runners": []
    }
    for argv in (
        ["api", "-X=POST", _REG],
        ["api", "-XPOST", _RM],
        ["api", "--method", "POST", _REG],
        ["api", "-X", "POST", _RM, "-f", "x=y"],
        ["api", "-X", "POST", "repos/o/r/actions/runners/remove-token"],
        ["api", "-X", "POST", "repos/{owner}/{repo}/actions/runners"],
        ["api", "-X", "DELETE", _RM],
    ):
        with pytest.raises(GitHubError, match="unsupported argv"):
            client.run(argv, json_output=True)
    assert [m for m, _, _ in sent(http)] == ["GET"]


def _enclosing_functions(tree: ast.AST) -> dict[ast.AST, str]:
    # ast.walk is breadth-first, so an inner function is visited after its
    # outer one and the innermost name wins.
    owner: dict[ast.AST, str] = {}
    for func in ast.walk(tree):
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(func):
                if node is not func:
                    owner[node] = func.name
    return owner


def _callee(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _is_provisioning_client(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _callee(node) == "ProvisioningGitHubClient"


def test_only_provisioning_sites_hand_ci_fleet_a_minting_client() -> None:
    """Census over src: which hand-off site passes which kind of client.

    Every call into a ci_fleet minting entry point passes a client built inline
    as ``ProvisioningGitHubClient(...)``, and that class is constructed nowhere
    else, so no allocation or observation hand-off can receive one.
    """
    minting_sites: set[tuple[str, str, str]] = set()
    wrong_client: list[str] = []
    constructions: list[str] = []
    wrapped_arguments: set[int] = set()
    for path in sorted(source_files(_SRC)):
        if path.name == "ci_fleet_provisioning_client.py":
            continue
        tree = parsed(path)
        owner = _enclosing_functions(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            where = f"{path.relative_to(_SRC)}:{node.lineno}"
            if _is_provisioning_client(node):
                constructions.append(where)
            callee = _callee(node)
            if callee not in _MINTING_CALLEES:
                continue
            minting_sites.add((path.name, owner.get(node, "<module>"), callee))
            index = _MINTING_CALLEES[callee]
            client = node.args[index] if len(node.args) > index else None
            if client is None:
                client = next((k.value for k in node.keywords if k.arg == "gh"), None)
            if client is None or not _is_provisioning_client(client):
                wrong_client.append(f"{where} {callee}")
            else:
                wrapped_arguments.add(id(client))

    assert minting_sites == _EXPECTED_MINTING_SITES
    assert wrong_client == [], "provisioning hand-off without ProvisioningGitHubClient"
    assert len(constructions) == len(wrapped_arguments) == len(_EXPECTED_MINTING_SITES), (
        "ProvisioningGitHubClient constructed outside a provisioning hand-off",
        constructions,
    )
