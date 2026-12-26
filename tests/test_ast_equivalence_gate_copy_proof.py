from __future__ import annotations

import argparse
import textwrap
from pathlib import Path

from charlie_work.ast_equivalence_gate import (
    CopiedSymbol,
    derive_copied_symbols,
    derive_moved_symbols,
    extract_symbols,
)
from charlie_work.ast_equivalence_gate_command import (
    run_ast_equivalence_check_command,
)
from charlie_work.subprocess_runner import RunResult

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_verbatim_copy_is_detected_as_equivalent() -> None:
    func_source = "def helper():\n    return 42\n"
    base = {"src/a.py": extract_symbols(func_source, "a.py")}
    head = {
        "src/a.py": extract_symbols(func_source, "a.py"),
        "src/b.py": extract_symbols(func_source, "b.py"),
    }
    moved = derive_moved_symbols(base, head)
    assert moved == [], "a copy (original retained) is not a move"
    copied = derive_copied_symbols(base, head)
    assert len(copied) == 1
    assert copied[0].name == "helper"
    assert copied[0].source_file == "src/a.py"
    assert copied[0].dest_file == "src/b.py"
    assert copied[0].equivalent is True


def test_non_equivalent_copy_is_flagged() -> None:
    original = "def helper():\n    return 42\n"
    modified = "def helper():\n    return 99\n"
    base = {"src/a.py": extract_symbols(original, "a.py")}
    head = {
        "src/a.py": extract_symbols(original, "a.py"),
        "src/b.py": extract_symbols(modified, "b.py"),
    }
    copied = derive_copied_symbols(base, head)
    assert len(copied) == 1
    assert copied[0].equivalent is False


def test_no_copy_when_symbol_is_purely_new() -> None:
    new_source = "def brand_new():\n    return 1\n"
    base: dict[str, dict[str, str]] = {}
    head = {"src/new.py": extract_symbols(new_source, "new.py")}
    copied = derive_copied_symbols(base, head)
    assert copied == []


def test_copy_not_double_reported_as_move() -> None:
    func_source = "def helper():\n    return 42\n"
    base = {"src/a.py": extract_symbols(func_source, "a.py")}
    head = {"src/b.py": extract_symbols(func_source, "b.py")}
    moved = derive_moved_symbols(base, head)
    assert len(moved) == 1, "a removal+addition is a move"
    copied = derive_copied_symbols(base, head)
    assert copied == [], "a move must not be double-reported as a copy"


def test_class_method_copy_between_classes() -> None:
    original = textwrap.dedent("""
        class Origin:
            def helper(self):
                return 1
    """)
    copy = textwrap.dedent("""
        class Replica:
            def helper(self):
                return 1
    """)
    base = {"src/origin.py": extract_symbols(original, "origin.py")}
    head = {
        "src/origin.py": extract_symbols(original, "origin.py"),
        "src/replica.py": extract_symbols(copy, "replica.py"),
    }
    copied = derive_copied_symbols(base, head)
    method_copies = [c for c in copied if c.name == "helper"]
    assert len(method_copies) == 1
    assert method_copies[0].source_class == "Origin"
    assert method_copies[0].dest_class == "Replica"
    assert method_copies[0].equivalent is True


def test_real_1544_extraction_is_verbatim_copy() -> None:
    runner_path = _REPO_ROOT / "src" / "charlie_work" / "subprocess_runner.py"
    windows_path = _REPO_ROOT / "src" / "charlie_work" / "attachment_contracts" / "_windows.py"
    assert runner_path.is_file(), "subprocess_runner.py must exist"
    assert windows_path.is_file(), "attachment_contracts/_windows.py must exist"

    runner_syms = extract_symbols(runner_path.read_text(encoding="utf-8"), str(runner_path))
    windows_syms = extract_symbols(windows_path.read_text(encoding="utf-8"), str(windows_path))

    assert "no_console_window_kwargs" in runner_syms, "original must define the helper"
    assert "no_console_window_kwargs" in windows_syms, "inlined copy must define the helper"
    assert runner_syms["no_console_window_kwargs"] == windows_syms["no_console_window_kwargs"], (
        "no_console_window_kwargs was NOT copied verbatim: the AST dumps of "
        "subprocess_runner's and _windows's definitions differ"
    )


def test_real_1544_extraction_detected_by_derive_copied_symbols() -> None:
    runner_path = _REPO_ROOT / "src" / "charlie_work" / "subprocess_runner.py"
    windows_path = _REPO_ROOT / "src" / "charlie_work" / "attachment_contracts" / "_windows.py"
    runner_rel = "src/charlie_work/subprocess_runner.py"
    windows_rel = "src/charlie_work/attachment_contracts/_windows.py"
    runner_syms = extract_symbols(runner_path.read_text(encoding="utf-8"), runner_rel)
    windows_syms = extract_symbols(windows_path.read_text(encoding="utf-8"), windows_rel)

    base = {runner_rel: runner_syms}
    head = {runner_rel: runner_syms, windows_rel: windows_syms}

    copied = derive_copied_symbols(base, head)
    ncwk = [c for c in copied if c.name == "no_console_window_kwargs"]
    assert len(ncwk) == 1
    assert ncwk[0].source_file == runner_rel
    assert ncwk[0].dest_file == windows_rel
    assert ncwk[0].equivalent is True


def _make_run_result(stdout: str = "", ok: bool = True) -> RunResult:
    return RunResult(
        returncode=0 if ok else 1,
        stdout=stdout,
        stderr="",
        error=None if ok else "error",
    )


def test_cli_emits_copied_symbol_for_1544_layout(monkeypatch, tmp_path: Path) -> None:
    from charlie_work import cli as cli_module

    func_source = "def no_console_window_kwargs():\n    return {}\n"

    src = tmp_path / "src" / "charlie_work" / "attachment_contracts"
    src.mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "charlie_work" / "subprocess_runner.py").parent.mkdir(
        parents=True, exist_ok=True
    )
    (tmp_path / "src" / "charlie_work" / "subprocess_runner.py").write_text(
        func_source, encoding="utf-8"
    )
    (src / "_windows.py").write_text(func_source, encoding="utf-8")
    (src / "__init__.py").write_text("", encoding="utf-8")

    diff_stdout = "src/charlie_work/attachment_contracts/_windows.py\n"

    def mock_run_captured(cmd, cwd, timeout_seconds=60, **kw):
        if "diff" in cmd and "--name-only" in cmd:
            return _make_run_result(stdout=diff_stdout)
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

    monkeypatch.setattr(cli_module, "run_captured", mock_run_captured)
    monkeypatch.setattr(cli_module, "bootstrap_command", mock_bootstrap)

    args = argparse.Namespace(
        command="ast-equivalence-check",
        base="base",
        shim_file=None,
        output=None,
        generate_shims=None,
        repo=None,
        config=None,
        fleet_dir=None,
        dry_run=True,
    )
    result = run_ast_equivalence_check_command(args)
    assert result.ok is True
    copied = result.data["copied_symbols"]
    assert len(copied) == 1, (
        f"expected 1 copied symbol for the #1544 layout, got {len(copied)}: {copied}"
    )
    assert copied[0]["name"] == "no_console_window_kwargs"
    assert copied[0]["source_file"] == "src/charlie_work/subprocess_runner.py"
    assert copied[0]["dest_file"] == "src/charlie_work/attachment_contracts/_windows.py"
    assert copied[0]["equivalent"] is True
    assert result.data["moved_symbols"] == []


def test_copied_symbol_dataclass_is_frozen() -> None:
    sym = CopiedSymbol(
        name="x",
        source_file="a.py",
        dest_file="b.py",
        source_class=None,
        dest_class=None,
        equivalent=True,
    )
    try:
        sym.equivalent = False  # type: ignore[misc]
    except Exception:
        return
    raise AssertionError("CopiedSymbol must be frozen (mutation must raise)")
