from __future__ import annotations

import ast
import io
import re
import tokenize
from pathlib import Path
from _src_ast import source_text

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "charlie_work"
TESTS = REPO_ROOT / "tests"

ENTRY_MODULES: tuple[str, ...] = (
    "cli",
    "__main__",
    "merge_preflight_hook",
    "cloud_session/watch",
)

MARKER = "rollback_path"

KNOWN_LIVE = {"cli", "config", "workflow"}


def _package_tree_files() -> list[Path]:
    files = sorted(SRC.glob("*.py"))
    pending = [SRC]
    while pending:
        current = pending.pop()
        for child in sorted(current.iterdir()):
            if child.is_dir() and (child / "__init__.py").is_file():
                files.extend(sorted(child.glob("*.py")))
                pending.append(child)
    return files


def _node_name(path: Path) -> str:
    return path.relative_to(SRC).with_suffix("").as_posix()


def _resolve_node(parts: list[str], known: set[str]) -> str | None:
    for n in range(len(parts), 0, -1):
        prefix = "/".join(parts[:n])
        if prefix in known:
            return prefix
        if prefix + "/__init__" in known:
            return prefix + "/__init__"
    return None


_EDGE_HINT = re.compile(r"charlie_work\.|from\s*\.")


def _import_statement_spans(text: str) -> list[tuple[int, int, int, int]]:
    spans: list[tuple[int, int, int, int]] = []
    start: tuple[int, int] | None = None
    prev: tokenize.TokenInfo | None = None
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if start is not None:
            if tok.type == tokenize.NEWLINE:
                spans.append((*start, *tok.end))
                start = None
                prev = tok
            continue
        if tok.type in (tokenize.COMMENT, tokenize.NL):
            continue
        if (
            tok.type == tokenize.NAME
            and tok.string in ("import", "from")
            and (
                prev is None
                or prev.type in (tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT)
                or prev.string in (";", ":")
            )
        ):
            start = tok.start
            continue
        prev = tok
    return spans


def _sibling_imports(path: Path, known: set[str]) -> set[str]:
    pkg_parts = path.parent.relative_to(SRC).parts
    found: set[str] = set()

    def add(node: str | None) -> None:
        if node is None:
            return
        found.add(node)
        ancestors = node.split("/")[:-1]
        for i in range(1, len(ancestors) + 1):
            init = "/".join(ancestors[:i]) + "/__init__"
            if init in known:
                found.add(init)

    text = source_text(path)
    if _EDGE_HINT.search(text) is None:
        return found
    lines = text.splitlines(keepends=True)
    for srow, scol, erow, ecol in _import_statement_spans(text):
        if srow == erow:
            snippet = lines[srow - 1][scol:ecol]
        else:
            snippet = "".join(
                [lines[srow - 1][scol:], *lines[srow : erow - 1], lines[erow - 1][:ecol]]
            )
        for node in ast.parse(snippet, filename=str(path)).body:
            if isinstance(node, ast.ImportFrom):
                level = node.level or 0
                if level > len(pkg_parts) + 1:
                    continue
                if level == 0:
                    if not (node.module and node.module.startswith("charlie_work.")):
                        continue
                    base = node.module.split(".")[1:]
                else:
                    base = list(pkg_parts[: len(pkg_parts) - (level - 1)])
                    if node.module:
                        base.extend(node.module.split("."))
                add(_resolve_node(base, known))
                for alias in node.names:
                    add(_resolve_node([*base, alias.name], known))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("charlie_work."):
                        add(_resolve_node(alias.name.split(".")[1:], known))
    return found


def _graph() -> dict[str, set[str]]:
    files = _package_tree_files()
    known = {_node_name(p) for p in files}
    edges = {_node_name(p): _sibling_imports(p, known) for p in files}

    fold_owner: dict[str, str] = {}
    for child in sorted(SRC.iterdir()):
        if not (child.is_dir() and (child / "__init__.py").is_file()):
            continue
        prefix = child.name + "/"
        importers = {
            name
            for name, targets in edges.items()
            if "/" not in name
            and name != "__init__"
            and any(t == prefix + "__init__" or t.startswith(prefix) for t in targets)
        }
        if len(importers) == 1:
            fold_owner[child.name] = next(iter(importers))

    graph: dict[str, set[str]] = {}
    for name, targets in edges.items():
        owner = name
        if "/" in name:
            owner = fold_owner.get(name.split("/", 1)[0], name)
        graph.setdefault(owner, set()).update(targets)
    return graph


def _live_modules(graph: dict[str, set[str]] | None = None) -> set[str]:
    if graph is None:
        graph = _graph()
    seen: set[str] = set()
    stack = [e for e in ENTRY_MODULES if e in graph]
    stack.extend(n for n in graph if n.endswith("/__main__"))
    while stack:
        name = stack.pop()
        if name in seen or name not in graph:
            continue
        seen.add(name)
        stack.extend(graph[name])
    return seen


def _dormant_modules() -> set[str]:
    graph = _graph()
    live = _live_modules(graph)
    return {name for name in graph if name not in live and name != "__init__"}


def _test_file_candidates(module: str) -> list[str]:
    parts = module.split("/")
    if len(parts) == 1:
        return [f"test_{parts[0]}.py"]
    parent = "/".join(parts[:-1])
    return [f"{parent}/test_{parts[-1]}.py", f"test_{'_'.join(parts)}.py"]


def _modules_with_marker() -> set[str]:
    marked: set[str] = set()
    for path in sorted(TESTS.rglob("test_*.py")):
        if f"pytest.mark.{MARKER}" in path.read_text(encoding="utf-8"):
            marked.add(path.relative_to(TESTS).as_posix())
    return marked


def test_the_reachability_walk_actually_reaches_things() -> None:
    live = _live_modules()
    assert len(live) > 10, f"reachability walk returned {len(live)} modules -- graph is broken"
    missing = KNOWN_LIVE - live
    assert not missing, f"known-live modules were not reached: {sorted(missing)}"


def test_widened_graph_still_flags_a_genuine_island(tmp_path, monkeypatch) -> None:
    import sys

    src = tmp_path / "charlie_work"
    src.mkdir()
    (src / "cli.py").write_text("from . import workflow\n", encoding="utf-8")
    (src / "__main__.py").write_text("", encoding="utf-8")
    (src / "workflow.py").write_text("from . import orchestration\n", encoding="utf-8")
    (src / "module_map.py").write_text("", encoding="utf-8")
    (src / "_synthetic_island.py").write_text("", encoding="utf-8")
    orch = src / "orchestration"
    orch.mkdir()
    (orch / "__init__.py").write_text("", encoding="utf-8")
    (orch / "delegate.py").write_text("from .. import module_map\n", encoding="utf-8")

    monkeypatch.setattr(sys.modules[__name__], "SRC", src)
    dormant = _dormant_modules()

    assert "module_map" not in dormant, (
        "module_map fell dormant -- the _graph() widening is not folding "
        "orchestration delegate imports into the workflow node"
    )
    assert "_synthetic_island" in dormant, (
        "synthetic island was not flagged dormant -- the widening erased the "
        "guard's ability to detect a module no src/ importer reaches"
    )


def test_multi_importer_subpackage_keeps_modules_as_nodes(tmp_path, monkeypatch) -> None:
    import sys

    src = tmp_path / "charlie_work"
    src.mkdir()
    (src / "cli.py").write_text("from . import imp_a, imp_b\n", encoding="utf-8")
    (src / "__main__.py").write_text("", encoding="utf-8")
    (src / "imp_a.py").write_text("from . import pkg\n", encoding="utf-8")
    (src / "imp_b.py").write_text("from . import pkg\n", encoding="utf-8")
    pkg = src / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from . import live_mod\n", encoding="utf-8")
    (pkg / "live_mod.py").write_text("", encoding="utf-8")
    (pkg / "island_mod.py").write_text("", encoding="utf-8")
    (pkg / "__main__.py").write_text("", encoding="utf-8")

    monkeypatch.setattr(sys.modules[__name__], "SRC", src)
    dormant = _dormant_modules()

    assert "pkg/island_mod" in dormant, (
        "an island inside a non-folded subpackage must still be flagged -- "
        "the package's modules are nodes in their own right"
    )
    assert "pkg/live_mod" not in dormant
    assert "pkg/__init__" not in dormant
    assert "pkg/__main__" not in dormant, (
        "a subpackage __main__.py is a `python -m` entry point, derived from "
        "the tree -- it must never read as dormant"
    )


def test_every_dormant_fleet_module_has_its_tests_marked_and_no_others_do() -> None:
    dormant = _dormant_modules()
    expected = {
        candidate
        for name in dormant
        for candidate in _test_file_candidates(name)
        if (TESTS / candidate).is_file()
    }
    actual = _modules_with_marker()

    assert actual == expected, (
        f"tests marked '{MARKER}' do not match the dormant modules derived from the "
        f"import graph.\n"
        f"  dormant modules:      {sorted(dormant)}\n"
        f"  should be marked:     {sorted(expected)}\n"
        f"  actually marked:      {sorted(actual)}\n"
        f"  missing the marker:   {sorted(expected - actual)}\n"
        f"  marked but now live:  {sorted(actual - expected)}"
    )
