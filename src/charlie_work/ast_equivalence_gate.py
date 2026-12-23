from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from .ast_equivalence_stub_detection import _is_trivial_stub_dump


@dataclass(frozen=True)
class MovedSymbol:
    name: str
    source_file: str
    dest_file: str
    source_class: str | None
    dest_class: str | None
    equivalent: bool


@dataclass(frozen=True)
class CopiedSymbol:
    name: str
    source_file: str
    dest_file: str
    source_class: str | None
    dest_class: str | None
    equivalent: bool


@dataclass(frozen=True)
class StaleShim:
    name: str
    facade_module: str
    facade_file: str


@dataclass(frozen=True)
class GateResult:
    moved_symbols: tuple[MovedSymbol, ...]
    stale_shims: tuple[StaleShim, ...]
    base: str
    copied_symbols: tuple[CopiedSymbol, ...] = ()

    @property
    def equivalent_moves(self) -> tuple[MovedSymbol, ...]:
        return tuple(s for s in self.moved_symbols if s.equivalent)

    @property
    def non_equivalent_moves(self) -> tuple[MovedSymbol, ...]:
        return tuple(s for s in self.moved_symbols if not s.equivalent)

    @property
    def equivalent_copies(self) -> tuple[CopiedSymbol, ...]:
        return tuple(s for s in self.copied_symbols if s.equivalent)

    @property
    def non_equivalent_copies(self) -> tuple[CopiedSymbol, ...]:
        return tuple(s for s in self.copied_symbols if not s.equivalent)


def _dump_node(node: ast.AST) -> str:
    return ast.dump(node, include_attributes=False)


def extract_symbols(source: str, filename: str = "<unknown>") -> dict[str, str]:
    tree = ast.parse(source, filename=filename)
    symbols: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols[node.name] = _dump_node(node)
        elif isinstance(node, ast.ClassDef):
            symbols[node.name] = _dump_node(node)
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    qualified = f"{node.name}.{child.name}"
                    symbols[qualified] = _dump_node(child)
    return symbols


def _split_qualified(name: str) -> tuple[str, str | None]:
    if "." in name:
        cls, method = name.split(".", 1)
        return method, cls
    return name, None


def derive_moved_symbols(
    base_symbols_by_file: dict[str, dict[str, str]],
    head_symbols_by_file: dict[str, dict[str, str]],
) -> list[MovedSymbol]:
    moved: list[MovedSymbol] = []

    added_by_name: dict[str, list[tuple[str, str, str]]] = {}
    for path_b, head_syms_b in head_symbols_by_file.items():
        base_syms_b = base_symbols_by_file.get(path_b, {})
        for qname_b, dump_b in head_syms_b.items():
            if qname_b not in base_syms_b:
                bare_b, _ = _split_qualified(qname_b)
                added_by_name.setdefault(bare_b, []).append((path_b, qname_b, dump_b))

    for path_a, base_syms_a in base_symbols_by_file.items():
        head_syms_a = head_symbols_by_file.get(path_a, {})
        for qname_a, dump_a in base_syms_a.items():
            if qname_a in head_syms_a:
                continue
            bare_a, cls_a = _split_qualified(qname_a)
            candidates = added_by_name.get(bare_a, [])
            chosen: tuple[str, str, str] | None = None
            for path_b, qname_b, dump_b in candidates:
                if path_b == path_a:
                    continue
                if chosen is None:
                    chosen = (path_b, qname_b, dump_b)
                if not _is_trivial_stub_dump(dump_b):
                    chosen = (path_b, qname_b, dump_b)
                    break
            if chosen is not None:
                path_b, qname_b, dump_b = chosen
                _, cls_b = _split_qualified(qname_b)
                moved.append(
                    MovedSymbol(
                        name=bare_a,
                        source_file=path_a,
                        dest_file=path_b,
                        source_class=cls_a,
                        dest_class=cls_b,
                        equivalent=(dump_a == dump_b),
                    )
                )

    return moved


def derive_copied_symbols(
    base_symbols_by_file: dict[str, dict[str, str]],
    head_symbols_by_file: dict[str, dict[str, str]],
) -> list[CopiedSymbol]:
    copied: list[CopiedSymbol] = []

    survivors_by_name: dict[str, list[tuple[str, str, str]]] = {}
    for path_a, head_syms_a in head_symbols_by_file.items():
        base_syms_a = base_symbols_by_file.get(path_a, {})
        for qname_a, dump_a in head_syms_a.items():
            if qname_a in base_syms_a:
                bare_a, _ = _split_qualified(qname_a)
                survivors_by_name.setdefault(bare_a, []).append((path_a, qname_a, dump_a))

    for path_b, head_syms_b in head_symbols_by_file.items():
        base_syms_b = base_symbols_by_file.get(path_b, {})
        for qname_b, dump_b in head_syms_b.items():
            if qname_b in base_syms_b:
                continue
            bare_b, cls_b = _split_qualified(qname_b)
            for path_a, qname_a, dump_a in survivors_by_name.get(bare_b, []):
                if path_a == path_b:
                    continue
                _, cls_a = _split_qualified(qname_a)
                copied.append(
                    CopiedSymbol(
                        name=bare_b,
                        source_file=path_a,
                        dest_file=path_b,
                        source_class=cls_a,
                        dest_class=cls_b,
                        equivalent=(dump_a == dump_b),
                    )
                )
                break

    return copied


def _path_to_module(path: str, src_root: str = "src") -> str:
    p = path.replace("\\", "/")
    parts = p.split("/")
    if parts and parts[0] == src_root:
        parts = parts[1:]
    if parts and parts[-1] == "__init__.py":
        parts = parts[:-1]
    elif parts and parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    return ".".join(parts)


def generate_pep562_shim_source(
    facade_module_path: str,
    moved_symbols: list[MovedSymbol],
    src_root: str = "src",
) -> str:
    facade_module = _path_to_module(facade_module_path, src_root)

    module_shims: dict[str, str] = {}
    class_shims: dict[str, dict[str, tuple[str, str | None]]] = {}

    for sym in moved_symbols:
        if sym.source_file != facade_module_path:
            continue
        dest_module = _path_to_module(sym.dest_file, src_root)
        if sym.source_class is None:
            module_shims[sym.name] = dest_module
        else:
            class_shims.setdefault(sym.source_class, {})[sym.name] = (
                dest_module,
                sym.dest_class,
            )

    lines: list[str] = [
        f'"""PEP 562 facade shim for symbols moved out of {facade_module}.',
        "",
        "Auto-generated by the AST-equivalence gate (issue #1541).",
        "Do not edit by hand -- regenerate with `charlie ast-equivalence-check`.",
        '"""',
        "",
        "import importlib",
        "",
    ]

    if module_shims:
        lines.append("# Module-level re-exports (PEP 562 __getattr__).")
        lines.append("_REEXPORTS = {")
        for name in sorted(module_shims):
            lines.append(f"    {name!r}: {module_shims[name]!r},")
        lines.append("}")
        lines.append("")
        lines.append("")
        lines.append("def __getattr__(name):")
        lines.append('    """Re-export moved symbols from their new modules (PEP 562)."""')
        lines.append("    if name in _REEXPORTS:")
        lines.append("        mod = importlib.import_module(_REEXPORTS[name])")
        lines.append("        return getattr(mod, name)")
        lines.append('    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")')
        lines.append("")

    if class_shims:
        for cls_name in sorted(class_shims):
            shims = class_shims[cls_name]
            lines.append(f"# Class-level facade for members moved out of {cls_name}.")
            lines.append(f"_CLS_REEXPORTS_{cls_name} = {{")
            for name in sorted(shims):
                dest_module, dest_class = shims[name]
                lines.append(f"    {name!r}: ({dest_module!r}, {dest_class!r}),")
            lines.append("}")
            lines.append("")
            lines.append("")
            lines.append(f"class {cls_name}:")
            lines.append('    """Facade for members moved to other classes (auto-generated)."""')
            lines.append("")
            lines.append("    def __getattr__(self, name):")
            lines.append('        """Re-export moved members from their new classes."""')
            lines.append(f"        if name in _CLS_REEXPORTS_{cls_name}:")
            lines.append(f"            dest_module, dest_class = _CLS_REEXPORTS_{cls_name}[name]")
            lines.append("            mod = importlib.import_module(dest_module)")
            lines.append("            if dest_class is not None:")
            lines.append("                return getattr(getattr(mod, dest_class), name)")
            lines.append("            return getattr(mod, name)")
            lines.append(
                "        raise AttributeError("
                'f"{type(self).__name__!r} object has no attribute {name!r}")'
            )
            lines.append("")

    if not module_shims and not class_shims:
        lines.append("# No symbols moved out of this module.")
        lines.append("")

    return "\n".join(lines)


_SHIM_MAPPING_RE = re.compile(r"^(\w+)\s*=\s*\{", re.MULTILINE)
_SHIM_ENTRY_RE = re.compile(r"^\s*['\"](\w+)['\"]\s*:", re.MULTILINE)

_DEFAULT_EXCLUDE_DIRS: frozenset[str] = frozenset(
    {".venv", ".git", "__pycache__", "build", "dist", ".tox", ".eggs"}
)


def parse_shim_mapping(source: str) -> list[str]:
    names: list[str] = []
    for match in _SHIM_MAPPING_RE.finditer(source):
        block_start = match.end()
        depth = 1
        i = block_start
        while i < len(source) and depth > 0:
            if source[i] == "{":
                depth += 1
            elif source[i] == "}":
                depth -= 1
            i += 1
        block = source[block_start : i - 1]
        for entry in _SHIM_ENTRY_RE.finditer(block):
            names.append(entry.group(1))
    return names


def _is_under_excluded_dir(rel_parts: tuple[str, ...], exclude_dirs: frozenset[str]) -> bool:
    return any(part in exclude_dirs for part in rel_parts[:-1])


def find_stale_facade_shims(
    facade_file: str,
    facade_source: str,
    repo_root: Path,
    exclude_paths: frozenset[str] = frozenset(),
    exclude_dirs: frozenset[str] = _DEFAULT_EXCLUDE_DIRS,
) -> list[StaleShim]:
    shim_names = parse_shim_mapping(facade_source)
    if not shim_names:
        return []

    facade_module = _path_to_module(facade_file)
    stale: list[StaleShim] = []

    imported_names: set[str] = set()
    for py_file in repo_root.rglob("*.py"):
        rel_parts = py_file.relative_to(repo_root).parts
        rel = "/".join(rel_parts)
        if rel == facade_file or rel in exclude_paths:
            continue
        if _is_under_excluded_dir(rel_parts, exclude_dirs):
            continue
        try:
            tree = ast.parse(
                py_file.read_text(encoding="utf-8", errors="surrogateescape"),
                filename=str(py_file),
            )
        except (SyntaxError, OSError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == facade_module:
                for alias in node.names:
                    imported_names.add(alias.name)

    for name in shim_names:
        if name not in imported_names:
            stale.append(
                StaleShim(
                    name=name,
                    facade_module=facade_module,
                    facade_file=facade_file,
                )
            )
    return stale


def render_review_packet(result: GateResult) -> str:
    lines: list[str] = [
        "## AST-equivalence gate (issue #1541)",
        "",
        f"Base: `{result.base}`",
        "",
    ]

    if result.moved_symbols:
        lines.append("### Moved symbols")
        lines.append("")
        lines.append("| Symbol | Source | Destination | Equivalent |")
        lines.append("|--------|--------|-------------|------------|")
        for sym in result.moved_symbols:
            src = sym.source_file
            dst = sym.dest_file
            if sym.source_class:
                src = f"{src}::{sym.source_class}"
            if sym.dest_class:
                dst = f"{dst}::{sym.dest_class}"
            status = "yes (verbatim)" if sym.equivalent else "**NO -- review**"
            lines.append(f"| `{sym.name}` | `{src}` | `{dst}` | {status} |")
        lines.append("")

        eq = len(result.equivalent_moves)
        neq = len(result.non_equivalent_moves)
        lines.append(f"**Summary:** {eq} equivalent, {neq} non-equivalent.")
        lines.append("")
    else:
        lines.append("No symbols moved between files in this PR.")
        lines.append("")

    if result.copied_symbols:
        lines.append("### Copied symbols (two-copy extraction, e.g. #1544 Stage 1)")
        lines.append("")
        lines.append("| Symbol | Surviving original | Copy destination | Equivalent |")
        lines.append("|--------|--------------------|------------------|------------|")
        for sym in result.copied_symbols:
            src = sym.source_file
            dst = sym.dest_file
            if sym.source_class:
                src = f"{src}::{sym.source_class}"
            if sym.dest_class:
                dst = f"{dst}::{sym.dest_class}"
            status = "yes (verbatim)" if sym.equivalent else "**NO -- review**"
            lines.append(f"| `{sym.name}` | `{src}` | `{dst}` | {status} |")
        lines.append("")

        eq = len(result.equivalent_copies)
        neq = len(result.non_equivalent_copies)
        lines.append(f"**Summary:** {eq} verbatim copy(ies), {neq} non-equivalent.")
        lines.append("")
    else:
        lines.append("No symbols copied (original retained) in this PR.")
        lines.append("")

    if result.stale_shims:
        lines.append("### Stale facade shims (vulture sweep)")
        lines.append("")
        lines.append("| Name | Facade module |")
        lines.append("|------|---------------|")
        for shim in result.stale_shims:
            lines.append(f"| `{shim.name}` | `{shim.facade_module}` |")
        lines.append("")
        lines.append(
            f"**{len(result.stale_shims)}** stale shim(s) -- re-export entries "
            "nobody imports any more. Consider removing them."
        )
        lines.append("")

    lines.append(
        "_This packet is evidence for the human reviewer. Enforcement is the "
        "required_checks list (#1538), not this packet._"
    )
    return "\n".join(lines)
