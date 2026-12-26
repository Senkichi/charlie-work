from __future__ import annotations

import ast
import importlib
import json
import pkgutil
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest
from _src_ast import parsed

import charlie_work.orchestration as _orchestration
import charlie_work.workflow_delegation as wd

_ORCHESTRATION_DIR = Path(_orchestration.__file__).resolve().parent

_PARTIAL_MARKER = "partially initialized"


def _seed_partial_module(name: str, path: Path, *defs: str) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__file__ = str(path)
    for def_name in defs:

        def fn(self=None) -> None:  # noqa: ARG001
            return None

        fn.__module__ = name
        setattr(module, def_name, fn)
    return module


def _defs_below_workflow_import(source_path: Path) -> frozenset[str]:
    tree = parsed(source_path)
    import_lines = [
        node.lineno
        for node in tree.body
        if (
            isinstance(node, ast.Import)
            and any(alias.name == "charlie_work.workflow" for alias in node.names)
        )
        or (isinstance(node, ast.ImportFrom) and node.module == "charlie_work.workflow")
        or (
            isinstance(node, ast.ImportFrom)
            and node.level == 2
            and node.module in (None, "workflow")
        )
    ]
    if not import_lines:
        return frozenset()
    first = min(import_lines)
    return frozenset(
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.lineno > first
    )


def test_declared_top_level_defs_only_module_level_names(tmp_path: Path) -> None:
    src = tmp_path / "defs_src.py"
    src.write_text(
        "def top_a(self):\n    pass\n"
        "def top_b(self):\n    pass\n"
        "def __dunder__(self):\n    pass\n"
        "if True:\n"
        "    def in_if(self):\n        pass\n"
        "class _C:\n"
        "    def method(self):\n        pass\n"
        "def outer(self):\n"
        "    def nested(self):\n        pass\n",
        encoding="utf-8",
    )
    module = types.ModuleType("defs_src")
    module.__file__ = str(src)
    assert wd._declared_top_level_defs(module) == frozenset({"top_a", "top_b", "outer"})


def test_declared_top_level_defs_no_source_is_empty() -> None:
    module = types.ModuleType("no_file_synthetic")
    assert wd._declared_top_level_defs(module) == frozenset()
    module.__file__ = str(Path("nonexistent_dir") / "ghost.py")
    assert wd._declared_top_level_defs(module) == frozenset()


def test_assert_fully_initialized_raises_on_partial_module(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "partialpkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    leaf = pkg_dir / "leaf.py"
    leaf.write_text(
        "def _alpha(self):\n    return 'a'\ndef _beta(self):\n    return 'b'\n",
        encoding="utf-8",
    )

    sys.path.insert(0, str(tmp_path))
    importlib.invalidate_caches()
    try:
        pkg = importlib.import_module("partialpkg")
        partial = _seed_partial_module("partialpkg.leaf", leaf, "_alpha")
        sys.modules["partialpkg.leaf"] = partial

        with pytest.raises(ImportError) as exc_info:
            wd.discover_delegate_modules(pkg)
        message = str(exc_info.value)
        assert "partialpkg.leaf" in message
        assert _PARTIAL_MARKER in message
        assert "_beta" in message
        assert "import charlie_work.workflow" in message
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop("partialpkg", None)
        sys.modules.pop("partialpkg.leaf", None)
        importlib.invalidate_caches()


def test_assert_fully_initialized_accepts_complete_module(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "fullpkg"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    leaf = pkg_dir / "leaf.py"
    leaf.write_text(
        "def _alpha(self):\n    return 'a'\ndef _beta(self):\n    return 'b'\n",
        encoding="utf-8",
    )

    sys.path.insert(0, str(tmp_path))
    importlib.invalidate_caches()
    try:
        pkg = importlib.import_module("fullpkg")
        complete = _seed_partial_module("fullpkg.leaf", leaf, "_alpha", "_beta")
        sys.modules["fullpkg.leaf"] = complete

        discovered = wd.discover_delegate_modules(pkg)
        assert discovered == (complete,)
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop("fullpkg", None)
        sys.modules.pop("fullpkg.leaf", None)
        importlib.invalidate_caches()


def test_orchestration_submodule_first_import_fails_loud_subprocess() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import charlie_work.orchestration.state_maintenance"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, (
        "importing an orchestration submodule before charlie_work.workflow "
        "must fail, not silently install an incomplete delegate set"
    )
    assert _PARTIAL_MARKER in result.stderr
    assert "charlie_work.orchestration.state_maintenance" in result.stderr
    assert "_maybe_emit_operator_queue_impact" in result.stderr


def test_workflow_first_import_order_still_clean_subprocess() -> None:
    code = (
        "import charlie_work.workflow, charlie_work.orchestration.state_maintenance\n"
        "from charlie_work.workflow import OrchestratorApp\n"
        "assert hasattr(OrchestratorApp, '_maybe_emit_operator_queue_impact')\n"
        "print('clean')\n"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert "clean" in result.stdout


def test_every_orchestration_submodule_import_order_guarded_subprocess() -> None:
    submodule_paths = sorted(p for p in _ORCHESTRATION_DIR.glob("*.py") if p.stem != "__init__")
    must_raise = {p.stem for p in submodule_paths if _defs_below_workflow_import(p)}
    assert "state_maintenance" in must_raise

    names = sorted(
        info.name for info in pkgutil.iter_modules(_orchestration.__path__) if not info.ispkg
    )
    assert {p.stem for p in submodule_paths} == set(names)

    script = textwrap.dedent(
        """
        import importlib, json, sys

        names = json.loads(sys.argv[1])
        results = {}
        for name in names:
            full = "charlie_work.orchestration." + name
            for mod in [
                m
                for m in list(sys.modules)
                if m == "charlie_work.workflow"
                or m.startswith("charlie_work.orchestration.")
            ]:
                del sys.modules[mod]
            try:
                importlib.import_module(full)
            except ImportError as exc:
                results[name] = ["importerror", str(exc)]
            except BaseException as exc:  # noqa: BLE001
                results[name] = ["other", f"{type(exc).__name__}: {exc}"]
            else:
                results[name] = ["ok", ""]
        print("RESULTS=" + json.dumps(results))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script, json.dumps(names)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    results_line = next(line for line in result.stdout.splitlines() if line.startswith("RESULTS="))
    outcomes = json.loads(results_line[len("RESULTS=") :])
    assert set(outcomes) == set(names)

    raised = set()
    for name, (status, detail) in outcomes.items():
        assert status != "other", f"{name} failed with a non-ImportError: {detail}"
        if status == "importerror":
            assert _PARTIAL_MARKER in detail, (
                f"{name} raised an ImportError that is not the partial-module guard: {detail}"
            )
            raised.add(name)
    assert must_raise <= raised, (
        f"submodules with defs below their workflow import that imported "
        f"without raising: {sorted(must_raise - raised)}"
    )
