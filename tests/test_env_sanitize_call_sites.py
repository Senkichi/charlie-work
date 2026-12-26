from __future__ import annotations

import ast
from pathlib import Path

import pytest
from _src_ast import parsed, source_files, source_text

_SRC_ROOT = Path(__file__).resolve().parent.parent / "src"


@pytest.fixture(scope="module")
def sanitize_env_call_sites() -> list[tuple[str, bool]]:
    found: list[tuple[str, bool]] = []
    for py_file in source_files(_SRC_ROOT):
        if "sanitize_env" not in source_text(py_file):
            continue
        tree = parsed(py_file)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            called = (isinstance(func, ast.Name) and func.id == "sanitize_env") or (
                isinstance(func, ast.Attribute) and func.attr == "sanitize_env"
            )
            if called:
                location = f"{py_file.relative_to(_SRC_ROOT.parent)}:{node.lineno}"
                found.append((location, any(kw.arg == "config" for kw in node.keywords)))
    return found


def test_sanitize_env_call_sites_in_src_all_pass_config(
    sanitize_env_call_sites: list[tuple[str, bool]],
) -> None:
    assert sanitize_env_call_sites, (
        "the scan found no sanitize_env( call sites under src/ -- the guard is blind, not green"
    )
    bad = [location for location, passes_config in sanitize_env_call_sites if not passes_config]
    assert not bad, (
        "every sanitize_env( call in src/ must pass config= (the None default "
        f"fails open and would leave api-provider keys in the worker base env): "
        f"{bad}"
    )
