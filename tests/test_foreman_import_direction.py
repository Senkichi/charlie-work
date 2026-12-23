from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

from _src_ast import parsed_source, source_text

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "charlie_work"
FOREMAN_PKG = SRC_ROOT / "foreman"

_ALLOWED_IMPORTERS = frozenset({"gang_command.py", "scheme_command.py"})

FOREMAN_TEXT_MARK = "foreman"


@dataclass(frozen=True)
class Edge:
    filename: str
    lineno: int
    module: str
    in_function: bool

    def __str__(self) -> str:
        scope = "nested" if self.in_function else "top-level"
        return f"{self.filename}:{self.lineno}: {scope} import of {self.module}"


def _function_scopes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                ids.add(id(child))
    return ids


def _package_parts(filename: str) -> list[str]:
    parts = list(Path(filename).parent.parts)
    return parts[1:] if parts and parts[0] == "src" else parts


def _resolve_from(filename: str, level: int, module: str | None) -> str:
    parts = _package_parts(filename)
    base = parts[: len(parts) - (level - 1)]
    return ".".join(base + (module.split(".") if module else []))


def _is_foreman_module(module: str) -> bool:
    return module == "charlie_work.foreman" or module.startswith("charlie_work.foreman.")


def find_foreman_edges(source: str, filename: str) -> list[Edge]:
    tree = parsed_source(source, filename)
    in_fn = _function_scopes(tree)
    edges: list[Edge] = []
    for node in ast.walk(tree):
        nested = id(node) in in_fn
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_foreman_module(alias.name):
                    edges.append(Edge(filename, node.lineno, alias.name, nested))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0:
                base = node.module or ""
            else:
                base = _resolve_from(filename, node.level, node.module)
            if _is_foreman_module(base):
                edges.append(Edge(filename, node.lineno, base, nested))
            else:
                for alias in node.names:
                    module = f"{base}.{alias.name}"
                    if _is_foreman_module(module):
                        edges.append(Edge(filename, node.lineno, module, nested))
                        break
    return edges


def find_violations(source: str, filename: str) -> list[Edge]:
    basename = Path(filename).name
    return [
        edge
        for edge in find_foreman_edges(source, filename)
        if not (basename in _ALLOWED_IMPORTERS and edge.in_function)
    ]


def _import_scan_relevant(text: str) -> bool:
    return FOREMAN_TEXT_MARK in text


def _scan_src() -> list[Edge]:
    violations: list[Edge] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        if FOREMAN_PKG in path.parents or path.parent == FOREMAN_PKG:
            continue
        source = source_text(path)
        if not _import_scan_relevant(source):
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        violations.extend(find_violations(source, rel))
    return violations


def test_no_module_outside_foreman_imports_the_package() -> None:
    violations = _scan_src()
    assert violations == [], (
        "ADR-0010: only the CLI command modules may import "
        "charlie_work.foreman, and only inside a function:\n"
        + "\n".join(f"  {v}" for v in violations)
    )


def test_foreman_prefilter_keeps_every_flaggable_spelling() -> None:
    flaggable = [
        ("import charlie_work.foreman", "src/charlie_work/anything.py"),
        ("import charlie_work.foreman.store", "src/charlie_work/anything.py"),
        ("import charlie_work.foreman as fm", "src/charlie_work/anything.py"),
        ("from charlie_work.foreman import store", "src/charlie_work/anything.py"),
        ("from charlie_work.foreman.store import read", "src/charlie_work/anything.py"),
        ("from charlie_work import foreman", "src/charlie_work/anything.py"),
        ("from charlie_work import foreman as fm", "src/charlie_work/anything.py"),
        ("from .foreman import store", "src/charlie_work/state.py"),
        ("from ..foreman import store", "src/charlie_work/dashboard/x.py"),
        ("from . import foreman", "src/charlie_work/cli.py"),
        ("def f():\n    from .foreman import store", "src/charlie_work/state.py"),
    ]
    for stmt, filename in flaggable:
        source = f"{stmt}\n"
        assert find_foreman_edges(source, filename), f"scan is blind to {stmt!r} in {filename}"
        assert _import_scan_relevant(source), f"prefilter drops {stmt!r}"


def _assert_command_module_edge_is_present_and_lazy(importer: str) -> None:
    source = (SRC_ROOT / importer).read_text(encoding="utf-8")
    edges = find_foreman_edges(source, f"src/charlie_work/{importer}")
    assert edges, f"{importer} lost its foreman edge — the CLI cannot reach the package"
    assert all(e.in_function for e in edges), (
        f"{importer}'s foreman import must stay function-local: "
        + ", ".join(str(e) for e in edges if not e.in_function)
    )


def test_gang_command_edge_is_present_and_lazy() -> None:
    _assert_command_module_edge_is_present_and_lazy("gang_command.py")


def test_scheme_command_edge_is_present_and_lazy() -> None:
    _assert_command_module_edge_is_present_and_lazy("scheme_command.py")


def test_find_violations_flags_top_level_import() -> None:
    dirty = "import charlie_work.foreman.store\n"
    violations = find_violations(dirty, "src/charlie_work/anything.py")
    assert len(violations) == 1
    assert not violations[0].in_function


def test_find_violations_flags_relative_import_outside_gang() -> None:
    dirty = "def f():\n    from .foreman import store\n"
    violations = find_violations(dirty, "src/charlie_work/state.py")
    assert len(violations) == 1
    assert violations[0].in_function


def test_find_violations_flags_relative_from_sibling_package() -> None:
    dirty = "from ..foreman import store\n"
    violations = find_violations(dirty, "src/charlie_work/dashboard/x.py")
    assert len(violations) == 1
    assert violations[0].module == "charlie_work.foreman"


def test_find_violations_flags_from_package_alias() -> None:
    dirty = "from charlie_work import foreman\n"
    violations = find_violations(dirty, "src/charlie_work/cli.py")
    assert len(violations) == 1


def test_find_violations_allows_gang_command_nested() -> None:
    clean = "def f():\n    from .foreman import store\n"
    assert find_violations(clean, "src/charlie_work/gang_command.py") == []


def test_find_violations_allows_scheme_command_nested() -> None:
    clean = "def f():\n    from .foreman import store\n"
    assert find_violations(clean, "src/charlie_work/scheme_command.py") == []


def test_find_violations_clean_source() -> None:
    clean = "from charlie_work import layout\nfrom . import state\n"
    assert find_violations(clean, "src/charlie_work/cli.py") == []
