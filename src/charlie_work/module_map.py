from __future__ import annotations

import ast
from pathlib import Path


def _module_dotted_name(py_file: Path, src_root: Path) -> str:
    rel = py_file.relative_to(src_root)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _module_docstring_first_line(tree: ast.Module) -> str:
    doc = ast.get_docstring(tree, clean=True)
    if not doc:
        return ""
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _public_surface_size(tree: ast.Module) -> int:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    if isinstance(node.value, (ast.List, ast.Tuple)):
                        return len(node.value.elts)
                    break
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if not node.name.startswith("_"):
                names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and not target.id.startswith("_"):
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and not node.target.id.startswith("_"):
                names.add(node.target.id)
    return len(names)


def _iter_package_py_files(package_dir: Path) -> list[Path]:
    return sorted(package_dir.rglob("*.py"))


def build_module_map(package_dir: Path, src_root: Path) -> str:
    if not package_dir.is_dir():
        return ""
    py_files = _iter_package_py_files(package_dir)
    if not py_files:
        return ""

    rows: list[tuple[str, str, int]] = []
    for py_file in py_files:
        dotted = _module_dotted_name(py_file, src_root)
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        doc_line = _module_docstring_first_line(tree)
        size = _public_surface_size(tree)
        rows.append((dotted, doc_line, size))

    rows.sort(key=lambda r: r[0])

    lines = [
        "## Module map",
        "",
        "Derived from the live tree at packet build time. Place new code in the "
        "module whose purpose matches it -- not in the largest file by default.",
        "",
        "| Module | Purpose (docstring first line) | Public surface |",
        "|---|---|---|",
    ]
    for dotted, doc_line, size in rows:
        purpose = doc_line.replace("|", "\\|") or "(no docstring)"
        lines.append(f"| `{dotted}` | {purpose} | {size} |")
    return "\n".join(lines) + "\n"
