from __future__ import annotations

import sqlite3
from pathlib import Path

from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import _LEVEL_BY_KIND
from charlie_work.module_map import MAX_SHOWN_NAMES, build_module_map
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp, WORKER_PROMPT_KEYS


def _make_tree(src_root: Path) -> Path:
    pkg = src_root / "charlie_work"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('"""charlie_work package."""\n', encoding="utf-8")
    (pkg / "workflow.py").write_text(
        '"""The god file.\n\nLots of things live here.\n"""\n'
        "import os\n\n"
        "def run():\n    pass\n\n"
        "class App:\n    pass\n\n"
        "_private = 1\n"
        "PUBLIC = 2\n",
        encoding="utf-8",
    )
    (pkg / "config.py").write_text(
        '"""Config value objects."""\n'
        '__all__ = ["LabelConfig", "DispatchConfig"]\n'
        "class LabelConfig:\n    pass\n\n"
        "class DispatchConfig:\n    pass\n",
        encoding="utf-8",
    )
    return pkg


def test_build_module_map_lists_modules_with_docstring_and_public_surface(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    _make_tree(src)

    section = build_module_map(src / "charlie_work", src)

    assert section.startswith("## Module map")
    assert "`charlie_work.workflow`" in section
    assert "The god file." not in section
    assert "| `charlie_work.workflow` | `run`, `App`, `PUBLIC` | 3 |" in section
    assert "`charlie_work.config`" in section
    assert "| `charlie_work.config` | `LabelConfig`, `DispatchConfig` | 2 |" in section
    assert "| `charlie_work` | (none) | 0 |" in section


def test_build_module_map_uses_all_length_when_defined(tmp_path: Path) -> None:
    src = tmp_path / "src"
    pkg = src / "charlie_work"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "shapes.py").write_text(
        '"""Shapes module."""\n'
        '__all__ = ["Circle", "Square"]\n'
        "class Circle:\n    pass\n\n"
        "class Square:\n    pass\n\n"
        "class _Internal:\n    pass\n\n"
        "def helper():\n    pass\n",
        encoding="utf-8",
    )

    section = build_module_map(pkg, src)

    assert "`charlie_work.shapes`" in section
    assert "| 2 |" in section


def test_build_module_map_counts_public_names_when_no_all(tmp_path: Path) -> None:
    src = tmp_path / "src"
    pkg = src / "charlie_work"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "utils.py").write_text(
        '"""Utils."""\n'
        "def public_func():\n    pass\n\n"
        "async def async_func():\n    pass\n\n"
        "class PublicClass:\n    pass\n\n"
        "CONSTANT = 1\n\n"
        "_private = 2\n\n"
        "def _helper():\n    pass\n",
        encoding="utf-8",
    )

    section = build_module_map(pkg, src)

    assert "`charlie_work.utils`" in section
    assert "| 4 |" in section


def test_build_module_map_marks_a_cut_name_list_and_keeps_the_full_count(tmp_path: Path) -> None:
    src = tmp_path / "src"
    pkg = src / "charlie_work"
    pkg.mkdir(parents=True)
    names = [f"name_{i}" for i in range(MAX_SHOWN_NAMES + 1)]
    source = "FIRST = 1\n" + "".join(f"def {name}():\n    pass\n\n" for name in names)
    (pkg / "wide.py").write_text(source, encoding="utf-8")

    section = build_module_map(pkg, src)

    shown = ", ".join(f"`{name}`" for name in names[:MAX_SHOWN_NAMES])
    assert f"| `charlie_work.wide` | {shown}, ... | {len(names) + 1} |" in section


def test_newly_added_module_appears_with_no_config_change(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _make_tree(src)

    first = build_module_map(src / "charlie_work", src)
    assert "charlie_work.new_module" not in first

    (src / "charlie_work" / "new_module.py").write_text(
        '"""A brand new module."""\ndef thing():\n    pass\n',
        encoding="utf-8",
    )

    second = build_module_map(src / "charlie_work", src)
    assert "`charlie_work.new_module`" in second
    assert "| `charlie_work.new_module` | `thing` | 1 |" in second


def test_build_module_map_empty_when_no_package_dir(tmp_path: Path) -> None:
    assert build_module_map(tmp_path / "nonexistent", tmp_path) == ""


def test_build_module_map_empty_when_no_py_files(tmp_path: Path) -> None:
    pkg = tmp_path / "src" / "charlie_work"
    pkg.mkdir(parents=True)
    assert build_module_map(pkg, tmp_path / "src") == ""


def test_build_module_map_sorted_deterministically(tmp_path: Path) -> None:
    src = tmp_path / "src"
    pkg = src / "charlie_work"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "zeta.py").write_text('"""z."""\n', encoding="utf-8")
    (pkg / "alpha.py").write_text('"""a."""\n', encoding="utf-8")
    (pkg / "mid.py").write_text('"""m."""\n', encoding="utf-8")

    section = build_module_map(pkg, src)

    lines = [ln for ln in section.splitlines() if ln.startswith("| `")]
    names = [ln.split("`")[1] for ln in lines]
    assert names == sorted(names)


def test_unparseable_file_omits_section_and_logs_warning_event(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    pkg = src / "charlie_work"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "broken.py").write_text("def (\n", encoding="utf-8")

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    value = app._build_module_map_value(issue_number=99)

    assert value == "", "a parse failure must yield an empty module_map (omitted section)"

    db_path = paths.state_file.parent / "events.db"
    assert db_path.exists(), "events.db must exist after a map failure"
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT kind, level, payload FROM events WHERE kind = 'worker_module_map_failed'"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1, f"expected one worker_module_map_failed event; got {rows}"
    kind, level, _payload = rows[0]
    assert kind == "worker_module_map_failed"
    assert level == "warning"


def test_missing_package_dir_omits_section_without_event(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    value = app._build_module_map_value(issue_number=1)

    assert value == ""
    db_path = paths.state_file.parent / "events.db"
    if db_path.exists():
        conn = sqlite3.connect(str(db_path))
        try:
            rows = conn.execute(
                "SELECT 1 FROM events WHERE kind = 'worker_module_map_failed'"
            ).fetchall()
        finally:
            conn.close()
        assert rows == [], "a missing package dir is not a failure"


def test_write_worker_prompt_includes_module_map_from_live_tree(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    _make_tree(src)

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    prompt_path = app._write_worker_prompt({"number": 1, "title": "T", "url": "u", "body": "b"})
    text = prompt_path.read_text(encoding="utf-8")

    assert "## Module map" in text
    assert "`charlie_work.workflow`" in text


def test_worker_module_map_failed_registered_as_warning() -> None:
    assert "worker_module_map_failed" in _LEVEL_BY_KIND
    assert _LEVEL_BY_KIND["worker_module_map_failed"] == "warning"


def test_module_map_is_a_worker_prompt_key() -> None:
    assert "module_map" in WORKER_PROMPT_KEYS
