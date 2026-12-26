"""Census of every client charlie-work hands to a ci_fleet entry point.

The read-only observation, allocation and start-up hand-offs pass the Edge
client (``<owner>.ci_fleet_client()``). Only provisioning and scale-down pass
``ProvisioningGitHubClient(...)``, the one client that can mint runner tokens.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

from _fakes_github import FakeGitHub
from _src_ast import parsed, source_files
from charlie_work.ci_fleet_provisioning_client import ProvisioningGitHubClient

_SRC = Path(__file__).resolve().parents[1] / "src" / "charlie_work"
_POSITIONAL_CLIENT_ARGS = {
    "observe_runner_pool": 0,
    "run_allocation_pass": 0,
    "run_allocation_pass_with_ci_fleet_guard": 0,
    "provision_runner": 0,
    "scale_down_idle_runners": 2,
}
_KEYWORD_CLIENT_ARGS = {"ensure_runners_started": "gh"}
_MINTING_CALLEES = frozenset({"provision_runner", "scale_down_idle_runners"})
_EXPECTED_READ_ONLY_SITES = {
    ("workflow.py", "status", "observe_runner_pool"),
    (
        "fleet_dispatch.py",
        "_run_fleet_allocation_prologue",
        "run_allocation_pass_with_ci_fleet_guard",
    ),
    ("fleet_dispatch.py", "_run_fleet_autoscale_prologue", "observe_runner_pool"),
    ("runners_pool_command.py", "run_runners_status", "observe_runner_pool"),
    ("runners_pool_command.py", "run_runners_ensure_started", "ensure_runners_started"),
    ("runners_pool_command.py", "run_runners_autoscale", "observe_runner_pool"),
    ("runners_provision_allocate_command.py", "run_runners_provision", "observe_runner_pool"),
    (
        "runners_provision_allocate_command.py",
        "run_runners_allocate",
        "run_allocation_pass_with_ci_fleet_guard",
    ),
}


def _callee(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _enclosing_functions(tree: ast.AST) -> dict[ast.AST, ast.FunctionDef | ast.AsyncFunctionDef]:
    # ast.walk is breadth-first, so a nested function is visited after its
    # outer one and the innermost owner wins.
    owner: dict[ast.AST, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for func in ast.walk(tree):
        if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(func):
                if node is not func:
                    owner[node] = func
    return owner


def _client_expression(call: ast.Call, callee: str) -> ast.AST | None:
    if callee in _POSITIONAL_CLIENT_ARGS:
        index = _POSITIONAL_CLIENT_ARGS[callee]
        return call.args[index] if len(call.args) > index else None
    keyword = _KEYWORD_CLIENT_ARGS[callee]
    return next(
        (keyword_node.value for keyword_node in call.keywords if keyword_node.arg == keyword), None
    )


def _handoff_calls() -> Iterator[
    tuple[Path, ast.FunctionDef | ast.AsyncFunctionDef | None, ast.Call, str, ast.AST | None]
]:
    for path in sorted(source_files(_SRC)):
        tree = parsed(path)
        enclosing = _enclosing_functions(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            callee = _callee(node)
            if callee not in _POSITIONAL_CLIENT_ARGS and callee not in _KEYWORD_CLIENT_ARGS:
                continue
            yield path, enclosing.get(node), node, callee, _client_expression(node, callee)


def _is_edge_client(node: ast.AST | None) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "ci_fleet_client"
        and not node.args
        and not node.keywords
    )


def _is_provisioning_client(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Call) and _callee(node) == "ProvisioningGitHubClient"


def _is_allocation_forward(
    owner: ast.FunctionDef | ast.AsyncFunctionDef | None, callee: str, client: ast.AST | None
) -> bool:
    if owner is None or callee != "run_allocation_pass" or not isinstance(client, ast.Name):
        return False
    if owner.name != "run_allocation_pass_with_ci_fleet_guard":
        return False
    parameters = [*owner.args.posonlyargs, *owner.args.args]
    return bool(parameters) and client.id == parameters[0].arg


def test_every_handoff_passes_the_edge_client_or_the_minting_client() -> None:
    wrong_client: list[str] = []
    for path, owner, call, callee, client in _handoff_calls():
        if _is_edge_client(client) or _is_provisioning_client(client):
            continue
        if _is_allocation_forward(owner, callee, client):
            continue
        rendered = "<missing>" if client is None else ast.unparse(client)
        wrong_client.append(f"{path.name}:{call.lineno} {callee} passes {rendered}")

    assert wrong_client == [], "ci_fleet hand-off client census violations:\n" + "\n".join(
        wrong_client
    )


def test_read_only_handoff_sites_are_exactly_the_known_set() -> None:
    read_only_sites: set[tuple[str, str, str]] = set()
    for path, owner, _call, callee, client in _handoff_calls():
        if _is_edge_client(client):
            owner_name = "<module>" if owner is None else owner.name
            read_only_sites.add((path.name, owner_name, callee))

    assert read_only_sites == _EXPECTED_READ_ONLY_SITES


def test_minting_handoffs_are_only_provisioning_and_scale_down() -> None:
    wrong_callee: list[str] = []
    for path, _owner, call, callee, client in _handoff_calls():
        if _is_provisioning_client(client) and callee not in _MINTING_CALLEES:
            wrong_callee.append(f"{path.name}:{call.lineno} {callee}")

    assert wrong_callee == [], "ProvisioningGitHubClient handed outside provisioning"


def test_provisioning_client_relays_reads_through_the_edge_client() -> None:
    fake = FakeGitHub()
    answer = {"runners": [{"id": 7}]}
    argv = ["api", "repos/o/r/actions/runners"]
    fake.ops.answer("ci_fleet_client.run", answer)
    client = ProvisioningGitHubClient(fake)

    assert client.run(argv, json_output=True) == answer
    assert fake.ops.calls_to("ci_fleet_client.run") == [
        ((argv,), {"json_output": True, "allow_failure": False})
    ]
