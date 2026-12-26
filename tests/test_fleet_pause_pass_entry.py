from __future__ import annotations

import argparse
import ast
import json
import logging
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from _src_ast import parsed
from charlie_work import cli, layout
from charlie_work import supervise as supervise_module
from charlie_work.command_result import CommandResult
from charlie_work.fleet_pause import (
    PASS_RUNNING_DEST,
    fleet_pause_pending,
    refuse_pass_while_paused,
    write_fleet_pause,
)
from charlie_work.supervise import SelfDeployResult
from charlie_work.supervise_loop import EXIT_FLEET_PAUSED

PACKAGE_DIR = Path(cli.__file__).resolve().parent

PASS_PRIMITIVE_NAMES = frozenset(
    {"fleet_loop", "self_deploy", "run_supervised", "run_fleet_supervise"}
)
PASS_PRIMITIVE_APP_METHODS = frozenset({"loop", "dispatch"})
DISPATCHERS = frozenset({"main", "run_command"})
SELF_GUARDED = {("fleet", "supervise"): ("fleet_dispatch", "run_fleet_supervise")}


def _parse(module_stem: str) -> ast.Module:
    return parsed(PACKAGE_DIR / f"{module_stem}.py")


_MODULE_FUNCTIONS: dict[str, dict[str, ast.FunctionDef]] = {}
_MODULE_IMPORTS: dict[str, dict[str, tuple[str, str]]] = {}


def _module_functions(module_stem: str) -> dict[str, ast.FunctionDef]:
    fns = _MODULE_FUNCTIONS.get(module_stem)
    if fns is None:
        fns = _MODULE_FUNCTIONS[module_stem] = {
            n.name: n for n in _parse(module_stem).body if isinstance(n, ast.FunctionDef)
        }
    return fns


def _module_imports(module_stem: str) -> dict[str, tuple[str, str]]:
    imports = _MODULE_IMPORTS.get(module_stem)
    if imports is None:
        imports = _MODULE_IMPORTS[module_stem] = out = {}
        for node in ast.walk(_parse(module_stem)):
            if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module:
                for alias in node.names:
                    out[alias.asname or alias.name] = (
                        node.module.split(".")[0],
                        alias.name,
                    )
    return imports


def _calls(node: ast.AST) -> Iterator[ast.Call]:
    return (n for n in ast.walk(node) if isinstance(n, ast.Call))


def _is_primitive(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id in PASS_PRIMITIVE_NAMES
    return (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "app"
        and func.attr in PASS_PRIMITIVE_APP_METHODS
    )


def _reaches_primitive(
    module_stem: str,
    fn_name: str,
    seen: set[tuple[str, str]] | None = None,
    memo: set[tuple[str, str]] | None = None,
) -> bool:
    seen = set() if seen is None else seen
    memo = set() if memo is None else memo
    key = (module_stem, fn_name)
    if key in memo:
        return True
    if key in seen:
        return False
    seen.add(key)
    local = _module_functions(module_stem)
    fn = local.get(fn_name)
    if fn is None:
        return False
    imports = _module_imports(module_stem)
    for call in _calls(fn):
        if _is_primitive(call):
            memo.add(key)
            return True
        if isinstance(call.func, ast.Name):
            name = call.func.id
            if name in DISPATCHERS and module_stem == "cli":
                continue
            if name in local and _reaches_primitive(module_stem, name, seen, memo):
                memo.add(key)
                return True
            if name in imports:
                target_module, original = imports[name]
                if (PACKAGE_DIR / f"{target_module}.py").exists() and _reaches_primitive(
                    target_module, original, seen, memo
                ):
                    memo.add(key)
                    return True
    return False


def _command_key(test: ast.expr) -> tuple[str, str] | None:
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Eq)
        and isinstance(test.left, ast.Attribute)
        and isinstance(test.left.value, ast.Name)
        and test.left.value.id == "args"
        and test.left.attr in ("command", "fleet_command")
        and isinstance(test.comparators[0], ast.Constant)
        and isinstance(test.comparators[0].value, str)
    ):
        return test.left.attr, test.comparators[0].value
    return None


def _walk_branches(
    stmts: list[ast.stmt], path: tuple[str, ...], out: dict[tuple[str, ...], list[ast.AST]]
) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.If):
            key = _command_key(stmt.test)
            if key is not None:
                sub = path + (key[1],)
                _walk_branches(stmt.body, sub, out)
                _walk_branches(stmt.orelse, path, out)
                continue
        if isinstance(stmt, ast.Try):
            _walk_branches(stmt.body, path, out)
            continue
        out.setdefault(path, []).append(stmt)


def _derive_pass_running_commands() -> set[tuple[str, ...]]:
    imports = _module_imports("cli")
    cli_functions = _module_functions("cli")
    found: set[tuple[str, ...]] = set()
    memo: set[tuple[str, str]] = set()
    for dispatcher in sorted(DISPATCHERS):
        branches: dict[tuple[str, ...], list[ast.AST]] = {}
        _walk_branches(cli_functions[dispatcher].body, (), branches)
        for path, nodes in branches.items():
            if not path:
                continue
            for node in nodes:
                for call in _calls(node):
                    if _is_primitive(call):
                        found.add(path)
                    elif isinstance(call.func, ast.Name):
                        name = call.func.id
                        if name in DISPATCHERS:
                            continue
                        if name in cli_functions and _reaches_primitive("cli", name, memo=memo):
                            found.add(path)
                        elif name in imports:
                            module, original = imports[name]
                            if (PACKAGE_DIR / f"{module}.py").exists() and _reaches_primitive(
                                module, original, memo=memo
                            ):
                                found.add(path)
    return found


_PASS_RUNNING_COMMANDS: set[tuple[str, ...]] | None = None


def _pass_running_commands() -> set[tuple[str, ...]]:
    global _PASS_RUNNING_COMMANDS
    if _PASS_RUNNING_COMMANDS is None:
        _PASS_RUNNING_COMMANDS = _derive_pass_running_commands()
    return _PASS_RUNNING_COMMANDS


def _leaf_commands(
    parser: argparse.ArgumentParser, prefix: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], argparse.ArgumentParser]]:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                yield from _leaf_commands(sub, (*prefix, name))
            return
    yield prefix, parser


def _marked_commands() -> set[tuple[str, ...]]:
    return {
        path
        for path, sub in _leaf_commands(cli.build_parser())
        if sub.get_default(PASS_RUNNING_DEST)
    }


def _consults_pause_flag(module_stem: str, fn_name: str) -> bool:
    fn = _module_functions(module_stem)[fn_name]
    return any(
        isinstance(c.func, ast.Name) and c.func.id == "fleet_pause_pending" for c in _calls(fn)
    )


def test_derivation_finds_the_entrypoints_named_in_the_issue() -> None:
    derived = _pass_running_commands()
    assert {("fleet", "bash-rats"), ("bash-rats",), ("fleet", "work"), ("work",)} <= derived
    assert ("fleet", "supervise") in derived


def test_derivation_does_not_flag_commands_that_run_no_pass() -> None:
    derived = _pass_running_commands()
    for path in (("fleet", "status"), ("fleet", "pause"), ("fleet", "resume"), ("roll-call",)):
        assert path not in derived


def test_the_pass_running_derivation_is_computed_once_per_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    derivations: list[None] = []
    monkeypatch.setattr(
        sys.modules[__name__],
        "_derive_pass_running_commands",
        lambda: derivations.append(None) or set(),
    )
    monkeypatch.setattr(sys.modules[__name__], "_PASS_RUNNING_COMMANDS", None)

    _pass_running_commands()
    _pass_running_commands()

    assert len(derivations) == 1


def test_the_derivation_scans_each_modules_imports_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module_scans: dict[int, int] = {}
    real_walk = ast.walk

    def counting_walk(node: ast.AST) -> Iterator[ast.AST]:
        if isinstance(node, ast.Module):
            module_scans[id(node)] = module_scans.get(id(node), 0) + 1
        return real_walk(node)

    monkeypatch.setattr(ast, "walk", counting_walk)
    _MODULE_IMPORTS.clear()
    _derive_pass_running_commands()

    assert module_scans
    assert max(module_scans.values()) == 1


def test_every_pass_running_command_is_gated() -> None:
    derived = _pass_running_commands()
    marked = _marked_commands()
    self_guarded = {
        path for path, (module, fn) in SELF_GUARDED.items() if _consults_pause_flag(module, fn)
    }
    unguarded = derived - marked - self_guarded
    assert not unguarded, (
        f"pass-running command(s) {sorted(unguarded)} skip the fleet pause gate: call "
        "fleet_pause.mark_pass_running(<parser>) on the command's parser (#2660)"
    )


def test_marker_is_only_on_commands_that_run_a_pass() -> None:
    assert _marked_commands() <= _pass_running_commands()


def test_self_guarded_commands_do_not_also_carry_the_shared_gate() -> None:
    assert not set(SELF_GUARDED) & _marked_commands()


def _pass_running_argvs() -> list[list[str]]:
    argvs = [list(path) for path in sorted(_marked_commands())]
    argvs.append(["bash-rats", "--once"])
    return argvs


def _argv_id(argv: list[str]) -> str:
    return "-".join(argv)


@pytest.fixture
def paused_fleet(tmp_path: Path) -> Path:
    fleet = tmp_path / "paused-fleet"
    fleet.mkdir()
    write_fleet_pause(str(fleet), reason="maintenance window")
    assert fleet_pause_pending(str(fleet))
    return fleet


@pytest.fixture
def pass_sentinels(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    reached: list[str] = []

    def _sentinel(name: str) -> Any:
        def _called(*_args: Any, **_kwargs: Any) -> Any:
            reached.append(name)
            raise AssertionError(f"{name} reached while the fleet is paused")

        return _called

    for name in ("self_deploy", "fleet_loop", "build_app", "run_fleet_supervise"):
        monkeypatch.setattr(cli, name, _sentinel(name))
    monkeypatch.setattr(supervise_module, "run_supervised", _sentinel("run_supervised"))
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: None)
    return reached


@pytest.mark.parametrize("argv", _pass_running_argvs(), ids=_argv_id)
def test_paused_fleet_refuses_pass_running_command(
    argv: list[str],
    paused_fleet: Path,
    pass_sentinels: list[str],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_pause"):
        rc = cli.main(["--fleet-dir", str(paused_fleet), *argv])

    assert rc == EXIT_FLEET_PAUSED == 5
    assert pass_sentinels == []
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert layout.FLEET_PAUSE_FILENAME in logged
    assert f"charlie {' '.join(argv[:-1] if argv[-1] == '--once' else argv)}" in logged
    assert layout.FLEET_PAUSE_FILENAME in capsys.readouterr().out
    assert fleet_pause_pending(str(paused_fleet))


@pytest.fixture
def handlers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    reached: list[str] = []
    ok = CommandResult(True, "stub", {"repos": {}, "digest": {}})

    def _stub(name: str) -> Any:
        def _called(*_args: Any, **_kwargs: Any) -> CommandResult:
            reached.append(name)
            return ok

        return _called

    for name in ("run_fleet_work", "run_fleet_bash_rats", "run_command"):
        monkeypatch.setattr(cli, name, _stub(name))
    monkeypatch.setattr(cli, "build_app", lambda _args: MagicMock(name="app"))
    return reached


@pytest.mark.parametrize("argv", _pass_running_argvs(), ids=_argv_id)
def test_ignore_pause_lets_the_command_through_and_logs_the_override(
    argv: list[str],
    paused_fleet: Path,
    handlers: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_pause"):
        rc = cli.main(["--fleet-dir", str(paused_fleet), *argv, "--ignore-pause"])

    assert rc == 0
    assert handlers, "--ignore-pause must reach the command's handler"
    overrides = [r.getMessage() for r in caplog.records if "--ignore-pause" in r.getMessage()]
    assert len(overrides) == 1
    assert layout.FLEET_PAUSE_FILENAME in overrides[0]
    assert "maintenance window" in overrides[0]
    assert fleet_pause_pending(str(paused_fleet))


@pytest.mark.parametrize("argv", _pass_running_argvs(), ids=_argv_id)
def test_unpaused_fleet_runs_pass_running_command_unlogged(
    argv: list[str], tmp_path: Path, handlers: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_pause"):
        rc = cli.main(["--fleet-dir", str(tmp_path / "running-fleet"), *argv])

    assert rc == 0
    assert handlers
    assert not [r for r in caplog.records if r.name == "charlie_work.fleet_pause"]


def test_dry_run_is_still_refused_while_paused(
    paused_fleet: Path, pass_sentinels: list[str]
) -> None:
    rc = cli.main(["--dry-run", "--fleet-dir", str(paused_fleet), "fleet", "bash-rats"])
    assert rc == EXIT_FLEET_PAUSED
    assert pass_sentinels == []


def test_json_output_reports_the_refusal(
    paused_fleet: Path, pass_sentinels: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(["--json", "--fleet-dir", str(paused_fleet), "fleet", "bash-rats"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == EXIT_FLEET_PAUSED
    assert payload["data"]["fleet_paused"] is True
    assert payload["data"]["reason"] == "maintenance window"
    assert payload["data"]["command"] == "fleet bash-rats"
    assert payload["data"]["flag"].endswith(layout.FLEET_PAUSE_FILENAME)


def test_torn_pause_flag_still_refuses(tmp_path: Path, pass_sentinels: list[str]) -> None:
    fleet = tmp_path / "torn"
    fleet.mkdir()
    layout.fleet_pause_path(str(fleet)).write_text("{torn", encoding="utf-8")
    assert cli.main(["--fleet-dir", str(fleet), "fleet", "bash-rats"]) == EXIT_FLEET_PAUSED
    assert pass_sentinels == []


def test_commands_that_run_no_pass_are_not_gated_while_paused(
    paused_fleet: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status = MagicMock(return_value=CommandResult(True, "status", {"repos": {}}))
    monkeypatch.setattr(cli, "run_fleet_status", status)
    assert cli.main(["--fleet-dir", str(paused_fleet), "fleet", "status"]) == 0
    status.assert_called_once()

    assert cli.main(["--fleet-dir", str(paused_fleet), "fleet", "resume"]) == 0
    assert not fleet_pause_pending(str(paused_fleet))


def test_gate_ignores_namespaces_without_the_marker(paused_fleet: Path) -> None:
    args = argparse.Namespace(command="work", fleet_dir=str(paused_fleet))
    assert refuse_pass_while_paused(args) is None


def test_real_fleet_bash_rats_handler_never_self_deploys_when_paused(
    paused_fleet: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deploy = MagicMock(
        return_value=SelfDeployResult(
            ok=True, pulled=True, changed=False, synced=False, message="up to date"
        )
    )
    loop = MagicMock(return_value=CommandResult(True, "ok", {"repos": {}}))
    monkeypatch.setattr(cli, "self_deploy", deploy)
    monkeypatch.setattr(cli, "fleet_loop", loop)
    monkeypatch.setattr(cli, "load_layered_config", lambda *a, **k: None)

    assert cli.main(["--fleet-dir", str(paused_fleet), "fleet", "bash-rats"]) == 5
    deploy.assert_not_called()
    loop.assert_not_called()

    assert (
        cli.main(["--fleet-dir", str(paused_fleet), "fleet", "bash-rats", "--ignore-pause"]) == 0
    )
    deploy.assert_called_once()
    loop.assert_called_once()
