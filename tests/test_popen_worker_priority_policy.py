from __future__ import annotations

import ast
from pathlib import Path

import charlie_work
from _src_ast import parsed, source_files, source_text

SRC = Path(charlie_work.__file__).parent
NORMAL_PRIORITY_MODULES = {"local_suite_runner.py"}


def _launch_sites() -> list[tuple[str, int, str | None]]:
    sites = []
    for path in source_files(SRC):
        if "popen_worker" not in source_text(path):
            continue
        tree = parsed(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name != "popen_worker":
                continue
            value = next((kw.value for kw in node.keywords if kw.arg == "priority"), None)
            label = value.attr if isinstance(value, ast.Attribute) else None
            sites.append((path.relative_to(SRC).as_posix(), node.lineno, label))
    return sites


def test_launch_sites_found() -> None:
    files = {site[0] for site in _launch_sites()}
    assert {"claude_code.py", "devin_shell.py", "local_suite_runner.py"} <= files


def test_every_launch_site_declares_the_policy_priority() -> None:
    wrong = [
        (f, line, label)
        for f, line, label in _launch_sites()
        if label != ("NORMAL" if f in NORMAL_PRIORITY_MODULES else "BELOW_NORMAL")
    ]
    assert wrong == []
