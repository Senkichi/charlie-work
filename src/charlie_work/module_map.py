from __future__ import annotations

import ast
from pathlib import Path

MAX_SHOWN_NAMES = 4


def _module_dotted_name(py_file: Path, src_root: Path) -> str:
    rel = py_file.relative_to(src_root)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _declared_all(tree: ast.Module) -> tuple[str, ...] | None:
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__all__":
                    if isinstance(node.value, (ast.List, ast.Tuple)):
                        return tuple(
                            elt.value
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                            else ast.unparse(elt)
                            for elt in node.value.elts
                        )
                    break
    return None


def _public_names(tree: ast.Module) -> tuple[str, ...]:
    declared = _declared_all(tree)
    if declared is not None:
        return declared
    definitions = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    targets = [
        target
        for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
    ]
    assigned = [target.id for target in targets if isinstance(target, ast.Name)]
    return tuple(
        dict.fromkeys(name for name in definitions + assigned if not name.startswith("_"))
    )


def _shown_names(names: tuple[str, ...]) -> str:
    if not names:
        return "(none)"
    shown = ", ".join(f"`{name}`" for name in names[:MAX_SHOWN_NAMES])
    return f"{shown}, ..." if len(names) > MAX_SHOWN_NAMES else shown


def _iter_package_py_files(package_dir: Path) -> list[Path]:
    return sorted(package_dir.rglob("*.py"))


def build_module_map(package_dir: Path, src_root: Path) -> str:
    if not package_dir.is_dir():
        return ""
    py_files = _iter_package_py_files(package_dir)
    if not py_files:
        return ""

    rows: list[tuple[str, tuple[str, ...]]] = []
    for py_file in py_files:
        dotted = _module_dotted_name(py_file, src_root)
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        rows.append((dotted, _public_names(tree)))

    rows.sort(key=lambda r: r[0])

    lines = [
        "## Module map",
        "",
        "Derived from the live tree at packet build time. Place new code in the "
        "module whose purpose matches it -- not in the largest file by default.",
        "",
        "| Module | Main public names | Public surface |",
        "|---|---|---|",
    ]
    for dotted, names in rows:
        lines.append(f"| `{dotted}` | {_shown_names(names)} | {len(names)} |")
    return "\n".join(lines) + "\n"
