from __future__ import annotations

import ast
import functools
import os
import pathlib
import subprocess
import sys
import textwrap
from collections.abc import Callable

import pytest
from _src_ast import parsed

_RETIRING = ("ci_fleet.diff_journal", "ci_fleet.shadow_gate", "ci_fleet.shadow_pass")

_BLOCKER = '''
import sys

BLOCKED = {"ci_fleet.diff_journal", "ci_fleet.shadow_gate", "ci_fleet.shadow_pass"}


class _Blocker:
    """Make the retiring modules look deleted, not merely unimported."""

    def find_spec(self, name, path=None, target=None):
        if name in BLOCKED:
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


sys.meta_path.insert(0, _Blocker())
'''


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("CI_FLEET_MAP")}


def _run(body: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-c", _BLOCKER + textwrap.dedent(body)],
        capture_output=True,
        text=True,
        env=_clean_env(),
    )


def _run_unblocked(body: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(body)],
        capture_output=True,
        text=True,
        env=_clean_env(),
    )


def _module_scope_imports(path: pathlib.Path) -> set[str]:
    names: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(parsed(path))
    return names


def test_cli_has_no_module_scope_shadow_import() -> None:
    import charlie_work

    cli_py = pathlib.Path(charlie_work.__path__[0]) / "cli.py"
    assert cli_py.is_file(), f"expected {cli_py} to exist"

    offenders = sorted(
        name
        for name in _module_scope_imports(cli_py)
        if any(name == mod or name.startswith(f"{mod}.") for mod in _RETIRING)
    )

    assert not offenders, (
        "cli.py imports ci_fleet's retiring shadow cluster at module scope: "
        f"{offenders}. Issue #929 -- these must live inside "
        "run_runners_shadow_status so that retiring one of them breaks only "
        "`charlie runners shadow-status`, not `charlie runners allocate` and "
        "`fleet supervise`, whose entry points import this module."
    )


@functools.lru_cache(maxsize=1)
def _shadow_cluster_is_severable() -> str:
    probe = _run(
        """
        import ci_fleet.charlie_work_adapter
        print("ADAPTER_OK")
        """
    )
    if probe.returncode == 0 and "ADAPTER_OK" in probe.stdout:
        return ""
    return (
        "ci_fleet's installed tree couples the shadow cluster into "
        "charlie_work_adapter (adapter -> runner_allocation_pass -> shadow_pass), "
        "so the cluster cannot be made absent without breaking the adapter, and "
        "confinement is not observable here. Static coverage in "
        "test_cli_has_no_module_scope_shadow_import still applies. "
        f"Adapter probe stderr:\n{probe.stderr.strip()[-400:]}"
    )


def _require_severable_cluster() -> None:
    if reason := _shadow_cluster_is_severable():
        pytest.skip(reason)


def test_the_blocker_actually_blocks() -> None:
    control = _run_unblocked(
        """
        import ci_fleet.diff_journal
        print("PRESENT")
        """
    )
    assert control.returncode == 0, (
        "fixture premise gone: ci_fleet.diff_journal is not importable even without "
        f"the blocker, so this file can no longer prove anything.\n{control.stderr}"
    )
    assert "PRESENT" in control.stdout

    blocked = _run(
        """
        import ci_fleet.diff_journal
        """
    )

    assert blocked.returncode != 0, "blocker did not block; the other tests are vacuous"
    assert "diff_journal" in blocked.stderr


@pytest.mark.parametrize("runner", [_run, _run_unblocked], ids=["blocked", "unblocked"])
def test_subprocesses_do_not_carry_map_mode_env(
    monkeypatch: pytest.MonkeyPatch, runner: "Callable[..., subprocess.CompletedProcess[str]]"
) -> None:
    monkeypatch.setenv("CI_FLEET_MAP", "1")
    monkeypatch.setenv("CI_FLEET_MAP_NODEID", "tests/test_cli_import_isolation.py::probe")
    monkeypatch.setenv("CI_FLEET_MAP_ROOT", str(pathlib.Path(__file__).parent.parent))
    monkeypatch.setenv("CI_FLEET_MAP_DIR", str(pathlib.Path(__file__).parent))

    result = runner(
        """
        import os
        import sys
        if os.environ.get("CI_FLEET_MAP_NODEID"):
            print("LEAKED")
        elif getattr(sys, "_ci_fleet_map_child_started", False):
            print("ARMED")
        else:
            print("CLEAN")
        """
    )

    assert result.returncode == 0, result.stderr
    assert "CLEAN" in result.stdout


def test_ci_fleet_itself_still_imports_under_the_blocker() -> None:
    _require_severable_cluster()
    result = _run(
        """
        import ci_fleet
        import ci_fleet.charlie_work_adapter
        print("ADAPTER_OK")
        """
    )

    assert result.returncode == 0, result.stderr
    assert "ADAPTER_OK" in result.stdout


def test_cli_imports_without_the_shadow_cluster() -> None:
    _require_severable_cluster()
    result = _run(
        """
        import charlie_work.cli
        print("IMPORT_OK")
        """
    )

    assert result.returncode == 0, result.stderr
    assert "IMPORT_OK" in result.stdout


def test_the_parser_still_builds_without_the_shadow_cluster() -> None:
    _require_severable_cluster()
    result = _run(
        """
        import charlie_work.cli as cli

        parser = cli.build_parser()
        args = parser.parse_args(["runners", "allocate", "--dry-run"])
        assert args is not None
        print("PARSER_OK")
        """
    )

    assert result.returncode == 0, result.stderr
    assert "PARSER_OK" in result.stdout


def test_shadow_status_is_the_only_casualty() -> None:
    _require_severable_cluster()
    result = _run(
        """
        import argparse
        import charlie_work.cli as cli

        try:
            cli.run_runners_shadow_status(argparse.Namespace())
        except ModuleNotFoundError as exc:
            print("CONFINED:", exc.name)
        else:
            raise AssertionError("expected ModuleNotFoundError from the lazy import")
        """
    )

    assert result.returncode == 0, result.stderr
    assert "CONFINED: ci_fleet." in result.stdout
