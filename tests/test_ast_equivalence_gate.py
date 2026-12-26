from __future__ import annotations

import argparse
import ast
import importlib
import sys
import textwrap
from pathlib import Path

from charlie_work.ast_equivalence_gate import (
    GateResult,
    MovedSymbol,
    StaleShim,
    derive_moved_symbols,
    extract_symbols,
    find_stale_facade_shims,
    generate_pep562_shim_source,
    parse_shim_mapping,
    render_review_packet,
)
from charlie_work.ast_equivalence_gate_command import (
    run_ast_equivalence_check_command,
)
from charlie_work.subprocess_runner import RunResult
from _src_ast import parsed


def test_extract_symbols_top_level_function() -> None:
    source = "def foo():\n    return 42\n"
    syms = extract_symbols(source, filename="test.py")
    assert "foo" in syms
    tree = ast.parse(source)
    expected = ast.dump(tree.body[0], include_attributes=False)
    assert syms["foo"] == expected


def test_extract_symbols_class_and_methods() -> None:
    source = textwrap.dedent("""
        class MyClass:
            def method_a(self):
                return 1
            def method_b(self):
                return 2
    """)
    syms = extract_symbols(source, filename="test.py")
    assert "MyClass" in syms
    assert "MyClass.method_a" in syms
    assert "MyClass.method_b" in syms
    assert syms["MyClass"] != syms["MyClass.method_a"]


def test_extract_symbols_async_function() -> None:
    source = "async def aio():\n    return 1\n"
    syms = extract_symbols(source, filename="test.py")
    assert "aio" in syms


def test_extract_symbols_empty_file() -> None:
    assert extract_symbols("", filename="empty.py") == {}


def test_verbatim_move_is_detected_as_equivalent() -> None:
    func_source = "def moved_func():\n    return 42\n"
    base = {"src/a.py": extract_symbols(func_source, "a.py")}
    head = {"src/b.py": extract_symbols(func_source, "b.py")}
    moved = derive_moved_symbols(base, head)
    assert len(moved) == 1
    assert moved[0].name == "moved_func"
    assert moved[0].source_file == "src/a.py"
    assert moved[0].dest_file == "src/b.py"
    assert moved[0].equivalent is True


def test_non_equivalent_move_is_flagged() -> None:
    base_source = "def moved_func():\n    return 42\n"
    head_source = "def moved_func():\n    return 99\n"
    base = {"src/a.py": extract_symbols(base_source, "a.py")}
    head = {"src/b.py": extract_symbols(head_source, "b.py")}
    moved = derive_moved_symbols(base, head)
    assert len(moved) == 1
    assert moved[0].equivalent is False


def test_no_move_when_symbol_stays_in_place() -> None:
    source = "def stay():\n    return 1\n"
    base = {"src/a.py": extract_symbols(source, "a.py")}
    head = {"src/a.py": extract_symbols(source, "a.py")}
    moved = derive_moved_symbols(base, head)
    assert moved == []


def test_no_move_when_symbol_added_without_removal() -> None:
    new_source = "def new_func():\n    return 1\n"
    base: dict[str, dict[str, str]] = {}
    head = {"src/new.py": extract_symbols(new_source, "new.py")}
    moved = derive_moved_symbols(base, head)
    assert moved == []


def test_no_move_when_symbol_deleted_without_addition() -> None:
    source = "def gone():\n    return 1\n"
    base = {"src/a.py": extract_symbols(source, "a.py")}
    head: dict[str, dict[str, str]] = {"src/a.py": {}}
    moved = derive_moved_symbols(base, head)
    assert moved == []


def test_class_method_move_between_classes() -> None:
    base_source = textwrap.dedent("""
        class OldClass:
            def helper(self):
                return 1
    """)
    head_source = textwrap.dedent("""
        class NewClass:
            def helper(self):
                return 1
    """)
    base = {"src/old.py": extract_symbols(base_source, "old.py")}
    head = {"src/new.py": extract_symbols(head_source, "new.py")}
    moved = derive_moved_symbols(base, head)
    method_moves = [m for m in moved if m.name == "helper"]
    assert len(method_moves) == 1
    assert method_moves[0].source_class == "OldClass"
    assert method_moves[0].dest_class == "NewClass"
    assert method_moves[0].equivalent is True


def test_multiple_symbols_moved() -> None:
    base_source = textwrap.dedent("""
        def func_a():
            return 1
        def func_b():
            return 2
    """)
    head_source = textwrap.dedent("""
        def func_a():
            return 1
        def func_b():
            return 2
    """)
    base = {"src/old.py": extract_symbols(base_source, "old.py")}
    head = {"src/new.py": extract_symbols(head_source, "new.py")}
    moved = derive_moved_symbols(base, head)
    names = {m.name for m in moved}
    assert names == {"func_a", "func_b"}
    assert all(m.equivalent for m in moved)


def test_no_hardcoded_symbol_name_list_in_gate_source() -> None:
    import charlie_work.ast_equivalence_gate as gate_mod

    tree = parsed(Path(gate_mod.__file__))

    suspicious: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            elements = node.elts
            if all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in elements):
                vals = [e.value for e in elements]
                if len(vals) >= 2 and all(v.isidentifier() for v in vals):
                    suspicious.append(f"line {node.lineno}: {vals}")

    assert suspicious == [], (
        f"Gate source contains potential hardcoded symbol-name lists "
        f"(rule #9 violation): {suspicious}"
    )


def test_generate_module_level_shim() -> None:
    moved = [
        MovedSymbol(
            name="relocated_func",
            source_file="src/charlie_work/old_module.py",
            dest_file="src/charlie_work/new_module.py",
            source_class=None,
            dest_class=None,
            equivalent=True,
        ),
    ]
    shim = generate_pep562_shim_source("src/charlie_work/old_module.py", moved)
    assert "def __getattr__(name):" in shim
    assert "relocated_func" in shim
    assert "charlie_work.new_module" in shim
    assert "importlib" in shim


def test_generate_class_level_shim_resolves_through_dest_class(tmp_path: Path) -> None:
    pkg = tmp_path / "shim_test_cls_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "new_module.py").write_text(
        textwrap.dedent("""
            class NewClass:
                def moved_method(self):
                    return 42
        """),
        encoding="utf-8",
    )

    moved = [
        MovedSymbol(
            name="moved_method",
            source_file="shim_test_cls_pkg/old_module.py",
            dest_file="shim_test_cls_pkg/new_module.py",
            source_class="OldClass",
            dest_class="NewClass",
            equivalent=True,
        ),
    ]
    shim_source = generate_pep562_shim_source(
        "shim_test_cls_pkg/old_module.py", moved, src_root=""
    )
    (pkg / "old_module.py").write_text(shim_source, encoding="utf-8")

    sys.path.insert(0, str(tmp_path))
    try:
        old_mod = importlib.import_module("shim_test_cls_pkg.old_module")
        new_mod = importlib.import_module("shim_test_cls_pkg.new_module")
        OldClass = old_mod.OldClass
        NewClass = new_mod.NewClass

        resolved = OldClass().moved_method
        assert resolved is NewClass.moved_method
        assert resolved(NewClass()) == 42
        assert not hasattr(new_mod, "moved_method")
    finally:
        sys.path.remove(str(tmp_path))
        for mod_name in list(sys.modules):
            if mod_name.startswith("shim_test_cls_pkg"):
                del sys.modules[mod_name]


def test_generate_shim_no_moves() -> None:
    shim = generate_pep562_shim_source("src/charlie_work/old_module.py", [])
    assert "No symbols moved" in shim
    assert "def __getattr__" not in shim


def test_pep562_shim_resolves_old_and_new_import_paths(tmp_path: Path) -> None:
    pkg = tmp_path / "shim_test_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    new_module_source = textwrap.dedent("""
        VALUE = 42

        def relocated_func():
            return VALUE
    """)
    (pkg / "new_module.py").write_text(new_module_source, encoding="utf-8")

    moved = [
        MovedSymbol(
            name="relocated_func",
            source_file="shim_test_pkg/old_module.py",
            dest_file="shim_test_pkg/new_module.py",
            source_class=None,
            dest_class=None,
            equivalent=True,
        ),
    ]
    shim_source = generate_pep562_shim_source("shim_test_pkg/old_module.py", moved, src_root="")
    (pkg / "old_module.py").write_text(shim_source, encoding="utf-8")

    sys.path.insert(0, str(tmp_path))
    try:
        old_mod = importlib.import_module("shim_test_pkg.old_module")
        new_mod = importlib.import_module("shim_test_pkg.new_module")

        old_func = getattr(old_mod, "relocated_func")
        new_func = getattr(new_mod, "relocated_func")

        assert old_func is new_func
        assert old_func() == 42
    finally:
        sys.path.remove(str(tmp_path))
        for mod_name in list(sys.modules):
            if mod_name.startswith("shim_test_pkg"):
                del sys.modules[mod_name]


def test_stale_shim_detected_when_nobody_imports_it(tmp_path: Path) -> None:
    facade_source = textwrap.dedent("""
        import importlib

        _REEXPORTS = {
            'stale_name': 'some.other.module',
            'used_name': 'some.other.module',
        }

        def __getattr__(name):
            if name in _REEXPORTS:
                mod = importlib.import_module(_REEXPORTS[name])
                return getattr(mod, name)
            raise AttributeError(name)
    """)
    facade_path = tmp_path / "facade.py"
    facade_path.write_text(facade_source, encoding="utf-8")

    consumer_source = "from facade import used_name\n"
    (tmp_path / "consumer.py").write_text(consumer_source, encoding="utf-8")

    stale = find_stale_facade_shims(
        facade_file="facade.py",
        facade_source=facade_source,
        repo_root=tmp_path,
        exclude_paths=frozenset({"facade.py"}),
    )
    stale_names = {s.name for s in stale}
    assert "stale_name" in stale_names
    assert "used_name" not in stale_names


def test_no_stale_shims_when_all_imported(tmp_path: Path) -> None:
    facade_source = textwrap.dedent("""
        import importlib

        _REEXPORTS = {
            'name_a': 'some.module',
            'name_b': 'some.module',
        }

        def __getattr__(name):
            if name in _REEXPORTS:
                mod = importlib.import_module(_REEXPORTS[name])
                return getattr(mod, name)
            raise AttributeError(name)
    """)
    facade_path = tmp_path / "facade.py"
    facade_path.write_text(facade_source, encoding="utf-8")

    (tmp_path / "consumer.py").write_text("from facade import name_a, name_b\n", encoding="utf-8")

    stale = find_stale_facade_shims(
        facade_file="facade.py",
        facade_source=facade_source,
        repo_root=tmp_path,
        exclude_paths=frozenset({"facade.py"}),
    )
    assert stale == []


def test_stale_shim_detected_despite_venv_import_mask(tmp_path: Path) -> None:
    facade_source = textwrap.dedent("""
        import importlib

        _REEXPORTS = {
            'stale_name': 'some.other.module',
            'used_name': 'some.other.module',
        }

        def __getattr__(name):
            if name in _REEXPORTS:
                mod = importlib.import_module(_REEXPORTS[name])
                return getattr(mod, name)
            raise AttributeError(name)
    """)
    (tmp_path / "facade.py").write_text(facade_source, encoding="utf-8")

    (tmp_path / "consumer.py").write_text("from facade import used_name\n", encoding="utf-8")

    venv_dir = tmp_path / ".venv" / "lib" / "site-packages"
    venv_dir.mkdir(parents=True, exist_ok=True)
    (venv_dir / "third_party.py").write_text("from facade import stale_name\n", encoding="utf-8")

    stale = find_stale_facade_shims(
        facade_file="facade.py",
        facade_source=facade_source,
        repo_root=tmp_path,
        exclude_paths=frozenset({"facade.py"}),
    )
    stale_names = {s.name for s in stale}
    assert "stale_name" in stale_names, (
        "stale_name was masked by a .venv import -- directory exclusion is missing"
    )

    stale_unfiltered = find_stale_facade_shims(
        facade_file="facade.py",
        facade_source=facade_source,
        repo_root=tmp_path,
        exclude_paths=frozenset({"facade.py"}),
        exclude_dirs=frozenset(),
    )
    assert "stale_name" not in {s.name for s in stale_unfiltered}, (
        "mutation control failed: stale_name should be masked when .venv is scanned"
    )


def test_stale_shim_excludes_pycache_and_build_dirs(tmp_path: Path) -> None:
    facade_source = textwrap.dedent("""
        import importlib
        _REEXPORTS = {'stale_name': 'some.module'}
        def __getattr__(name):
            if name in _REEXPORTS:
                mod = importlib.import_module(_REEXPORTS[name])
                return getattr(mod, name)
            raise AttributeError(name)
    """)
    (tmp_path / "facade.py").write_text(facade_source, encoding="utf-8")

    for sub in ("__pycache__", "build", "dist", ".git"):
        d = tmp_path / sub
        d.mkdir(parents=True, exist_ok=True)
        (d / "mask.py").write_text("from facade import stale_name\n", encoding="utf-8")

    stale = find_stale_facade_shims(
        facade_file="facade.py",
        facade_source=facade_source,
        repo_root=tmp_path,
        exclude_paths=frozenset({"facade.py"}),
    )
    assert {s.name for s in stale} == {"stale_name"}


def test_parse_shim_mapping_extracts_names() -> None:
    source = textwrap.dedent("""
        _REEXPORTS = {
            'foo': 'mod.a',
            'bar': 'mod.b',
        }
        _CLS_REEXPORTS_MyClass = {
            'method1': 'mod.c',
        }
    """)
    names = parse_shim_mapping(source)
    assert set(names) == {"foo", "bar", "method1"}


def test_parse_shim_mapping_empty() -> None:
    assert parse_shim_mapping("# no shims here\n") == []


def test_render_review_packet_with_equivalent_move() -> None:
    result = GateResult(
        moved_symbols=(
            MovedSymbol(
                name="func",
                source_file="src/a.py",
                dest_file="src/b.py",
                source_class=None,
                dest_class=None,
                equivalent=True,
            ),
        ),
        stale_shims=(),
        base="abc123",
    )
    packet = render_review_packet(result)
    assert "AST-equivalence gate" in packet
    assert "func" in packet
    assert "verbatim" in packet
    assert "evidence" in packet.lower()


def test_render_review_packet_with_non_equivalent_move() -> None:
    result = GateResult(
        moved_symbols=(
            MovedSymbol(
                name="func",
                source_file="src/a.py",
                dest_file="src/b.py",
                source_class=None,
                dest_class=None,
                equivalent=False,
            ),
        ),
        stale_shims=(),
        base="abc123",
    )
    packet = render_review_packet(result)
    assert "NO" in packet or "review" in packet.lower()
    assert "non-equivalent" in packet.lower() or "0 equivalent" in packet


def test_render_review_packet_with_stale_shims() -> None:
    result = GateResult(
        moved_symbols=(),
        stale_shims=(StaleShim(name="stale", facade_module="old.mod", facade_file="old.py"),),
        base="abc123",
    )
    packet = render_review_packet(result)
    assert "stale" in packet.lower()
    assert "stale" in packet
    assert "vulture" in packet.lower()


def test_render_review_packet_no_moves() -> None:
    result = GateResult(
        moved_symbols=(),
        stale_shims=(),
        base="abc123",
    )
    packet = render_review_packet(result)
    assert "No symbols moved" in packet


def _make_run_result(stdout: str = "", ok: bool = True) -> RunResult:
    return RunResult(
        returncode=0 if ok else 1,
        stdout=stdout,
        stderr="",
        error=None if ok else "error",
    )


def _apply_cli_mocks(
    monkeypatch,
    tmp_path: Path,
    *,
    diff_stdout: str,
    base_old_source: str | None,
    generate_shims: str | None = None,
    create_files: bool = True,
) -> "argparse.Namespace":
    from charlie_work import cli as cli_module

    func_source = "def moved_func():\n    return 42\n"

    def mock_run_captured(cmd, cwd, timeout_seconds=60, **kw):
        if "diff" in cmd and "--name-only" in cmd:
            return _make_run_result(stdout=diff_stdout)
        if "show" in cmd:
            ref = cmd[cmd.index("show") + 1]
            path = ref.split(":", 1)[1] if ":" in ref else ""
            if "old.py" in path and "base" in ref and base_old_source is not None:
                return _make_run_result(stdout=base_old_source)
            return _make_run_result(stdout="", ok=False)
        return _make_run_result(stdout="", ok=False)

    def mock_bootstrap(args, **kwargs):
        from charlie_work.config import OrchestratorConfig
        from charlie_work.github import GitHub
        from charlie_work.paths import RuntimePaths

        return cli_module.CommandContext(
            repo_root=tmp_path,
            config=OrchestratorConfig(),
            paths=RuntimePaths.__new__(RuntimePaths),
            gh=GitHub(repo_root=tmp_path, runtime=None, dry_run=True),
        )

    if create_files:
        (tmp_path / "src").mkdir(parents=True, exist_ok=True)
        (tmp_path / "src" / "old.py").write_text("# moved out\n", encoding="utf-8")
        (tmp_path / "src" / "new.py").write_text(func_source, encoding="utf-8")

    monkeypatch.setattr(cli_module, "run_captured", mock_run_captured)
    monkeypatch.setattr(cli_module, "bootstrap_command", mock_bootstrap)

    return argparse.Namespace(
        command="ast-equivalence-check",
        base="base",
        shim_file=None,
        output=None,
        generate_shims=generate_shims,
        repo=None,
        config=None,
        fleet_dir=None,
        dry_run=True,
    )


def test_cli_ast_equivalence_check_detects_verbatim_move(monkeypatch, tmp_path: Path) -> None:
    args = _apply_cli_mocks(
        monkeypatch,
        tmp_path,
        diff_stdout="src/old.py\nsrc/new.py\n",
        base_old_source="def moved_func():\n    return 42\n",
    )
    result = run_ast_equivalence_check_command(args)
    assert result.ok is True
    assert len(result.data["moved_symbols"]) == 1
    assert result.data["moved_symbols"][0]["name"] == "moved_func"
    assert result.data["moved_symbols"][0]["equivalent"] is True


def test_cli_ast_equivalence_check_always_ok(monkeypatch, tmp_path: Path) -> None:
    args = _apply_cli_mocks(
        monkeypatch,
        tmp_path,
        diff_stdout="",
        base_old_source=None,
        create_files=False,
    )
    result = run_ast_equivalence_check_command(args)
    assert result.ok is True
    assert result.data["moved_symbols"] == []


def test_cli_ast_equivalence_check_generate_shims(monkeypatch, tmp_path: Path) -> None:
    args = _apply_cli_mocks(
        monkeypatch,
        tmp_path,
        diff_stdout="src/old.py\nsrc/new.py\n",
        base_old_source="def moved_func():\n    return 42\n",
        generate_shims="shims",
    )
    result = run_ast_equivalence_check_command(args)
    assert result.ok is True
    assert result.data["generated_shims"] == ["src/old.py"]
    shim_file = tmp_path / "shims" / "src" / "old.py"
    assert shim_file.exists(), "shim file was not written"
    shim_source = shim_file.read_text(encoding="utf-8")
    assert "def __getattr__(name):" in shim_source
    assert "moved_func" in shim_source
    assert "'new'" in shim_source


def test_cli_ast_equivalence_check_no_generate_shims_by_default(
    monkeypatch, tmp_path: Path
) -> None:
    args = _apply_cli_mocks(
        monkeypatch,
        tmp_path,
        diff_stdout="src/old.py\nsrc/new.py\n",
        base_old_source="def moved_func():\n    return 42\n",
    )
    result = run_ast_equivalence_check_command(args)
    assert result.ok is True
    assert result.data["generated_shims"] == []
    assert not (tmp_path / "shims").exists()
