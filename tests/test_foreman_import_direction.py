"""Import-direction guard: the hub never imports ``charlie_work.foreman``.

ADR-0010: the foreman is a *client* of the hub — no hub-side module may
import the package. The sanctioned edges are the two CLI command modules —
``charlie_work.gang_command`` and ``charlie_work.scheme_command`` (#3122) —
whose handlers import the package *inside functions* so that ``import
charlie_work.cli`` never loads it.

The scan is AST-based (same approach as ``tests/test_no_path_literals.py``):
comments and docstrings are invisible, each import carries whether it sits
inside a function body, and the checker is exercised against synthetic
sources so it cannot silently lose teeth.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

from _src_ast import parsed_source, source_text

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "charlie_work"
FOREMAN_PKG = SRC_ROOT / "foreman"

#: The modules allowed to import ``charlie_work.foreman`` — and only
#: inside a function body, so the package stays out of the CLI's import time.
#: ``gang_command`` owns the operator commands; ``scheme_command`` (#3122)
#: owns the foreman pass. The supervise loop is deliberately NOT here: it
#: spawns ``charlie scheme`` by argv and never imports the package.
_ALLOWED_IMPORTERS = frozenset({"gang_command.py", "scheme_command.py"})

#: Text gate for ``_scan_src``: every edge ``find_foreman_edges`` can
#: produce spells this token in the file's text -- import targets are
#: identifiers, not string literals, so they cannot be escaped, split, or
#: computed -- and a file without it holds no import the checker could flag.
#: Skipping it before the parse is what keeps the shared ``_src_ast``
#: cache's cold fill off this whole-tree scan under xdist (issue #3329; same
#: filter shape as the emit-name prefilter in
#: ``_instrumentation_kind_scanner``, #3221/#2751). Pinned spelling by
#: spelling in ``test_foreman_prefilter_keeps_every_flaggable_spelling``.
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
    """``id()`` of every node inside a function body."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                ids.add(id(child))
    return ids


def _package_parts(filename: str) -> list[str]:
    """The containing package of ``filename`` under ``src/`` as dotted parts."""
    parts = list(Path(filename).parent.parts)
    return parts[1:] if parts and parts[0] == "src" else parts


def _resolve_from(filename: str, level: int, module: str | None) -> str:
    """Resolve a relative ``from ...`` to its absolute base module."""
    parts = _package_parts(filename)
    base = parts[: len(parts) - (level - 1)]
    return ".".join(base + (module.split(".") if module else []))


def _is_foreman_module(module: str) -> bool:
    return module == "charlie_work.foreman" or module.startswith("charlie_work.foreman.")


def find_foreman_edges(source: str, filename: str) -> list[Edge]:
    """Every import of ``charlie_work.foreman*`` in ``source``, with scope."""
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
            # The statement may reach the package directly (``from .foreman
            # import store``) or via an alias (``from charlie_work import
            # foreman``). One edge per statement, naming what was reached.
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
    """Edges that break the rule: everything except the CLI seams' lazy imports."""
    basename = Path(filename).name
    return [
        edge
        for edge in find_foreman_edges(source, filename)
        if not (basename in _ALLOWED_IMPORTERS and edge.in_function)
    ]


def _import_scan_relevant(text: str) -> bool:
    """Could ``text`` hold an import ``find_foreman_edges`` can flag?

    Every spelling the checker resolves to ``charlie_work.foreman*`` writes
    the mark into the file's text: the module path in ``import
    charlie_work.foreman[.*]`` / ``from charlie_work.foreman[.*] import``
    and ``from .[..]foreman import``, the imported name in ``from
    charlie_work import foreman`` and ``from . import foreman``. A file
    without it yields no edge and is skipped before ``parsed_source()`` --
    the filter can only drop files, never edges.
    """
    return FOREMAN_TEXT_MARK in text


def _scan_src() -> list[Edge]:
    violations: list[Edge] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        if FOREMAN_PKG in path.parents or path.parent == FOREMAN_PKG:
            continue  # the package may import itself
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
    """Every import spelling ``find_foreman_edges`` can flag must survive the gate.

    ``_import_scan_relevant`` decides which files the scan parses, so a
    spelling it drops is a violation the guard can never flag. Each form the
    checker resolves to ``charlie_work.foreman*`` writes the mark verbatim;
    pin that spelling by spelling -- and that the scan really does flag each
    form, so the pin cannot go green by the scan going blind (same shape as
    ``test_edge_prefilter_keeps_every_flaggable_spelling`` and
    ``test_spawn_prefilter_never_skips_a_flaggable_spelling``).
    """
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
    """A sanctioned seam must exist — and stay function-local so cli import stays cheap."""
    source = (SRC_ROOT / importer).read_text(encoding="utf-8")
    edges = find_foreman_edges(source, f"src/charlie_work/{importer}")
    assert edges, f"{importer} lost its foreman edge — the CLI cannot reach the package"
    assert all(e.in_function for e in edges), (
        f"{importer}'s foreman import must stay function-local: "
        + ", ".join(str(e) for e in edges if not e.in_function)
    )


# Named per seam rather than parametrized: the collect-only gate (#1538)
# compares leaf names base-vs-head, and a rename or a parametrized leaf is a
# removal it enforces — each allowed importer keeps its own stable test name.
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
    """A nested import is still a violation outside the one sanctioned seam."""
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
