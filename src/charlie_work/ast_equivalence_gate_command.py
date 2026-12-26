from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .ast_equivalence_gate import (
    GateResult,
    StaleShim,
    derive_copied_symbols,
    derive_moved_symbols,
    extract_symbols,
    find_stale_facade_shims,
    generate_pep562_shim_source,
    render_review_packet,
)
from .command_result import CommandResult


def register_ast_equivalence_check_subparser(
    subparsers: argparse._SubParsersAction,
) -> None:
    parser = subparsers.add_parser(
        "ast-equivalence-check",
        help=(
            "CI gate (issue #1541): detect symbols moved between files in the "
            "PR diff and verify each is a verbatim relocation by comparing "
            "ast.dump(node, include_attributes=False) at base vs head. "
            "Generates PEP 562 facade shims for moved symbols, runs a vulture "
            "sweep for stale shims, and renders a review packet. The packet "
            "is evidence for the human reviewer -- enforcement is the "
            "required_checks list (#1538), not this gate."
        ),
    )
    parser.add_argument(
        "--base",
        default="origin/main",
        help="Git ref to diff against (default: origin/main). Uses the "
        "two-dot diff (base..HEAD), same as mojibake-check, for the same "
        "shallow-clone reason.",
    )
    parser.add_argument(
        "--shim-file",
        default=None,
        action="append",
        help="Path to an existing PEP 562 facade shim file to run the "
        "vulture stale-shim sweep against. May be passed multiple times. "
        "When omitted, the sweep is skipped (no shims to check).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Write the review packet to this file (in addition to stdout). "
        "When set, also writes to $GITHUB_STEP_SUMMARY if that env var is "
        "set (CI step-summary rendering).",
    )
    parser.add_argument(
        "--generate-shims",
        default=None,
        metavar="DIR",
        help="Generate PEP 562 facade shim source for each module that had "
        "symbols moved OUT of it in this diff, writing one file per facade "
        "module under DIR (preserving the source-relative path). This is the "
        "production call site for generate_pep562_shim_source: a relocation PR "
        "author runs `charlie ast-equivalence-check --generate-shims shims/` to "
        "produce the compat shims that keep old import paths resolving, then "
        "reviews and places them. Not wired into CI -- shims are generated "
        "on-demand by the author of a move, not on every PR.",
    )


def _git_changed_py_files(
    run_captured: Any, repo_root: Path, base: str
) -> tuple[list[str], str | None]:
    result = run_captured(
        ["git", "diff", "--name-only", f"{base}..HEAD"],
        cwd=repo_root,
        timeout_seconds=60,
    )
    if not result.ok:
        return [], result.error or result.stderr or "git diff --name-only failed"
    files = [f for f in result.stdout.splitlines() if f.endswith(".py")]
    return files, None


def _git_show_file(run_captured: Any, repo_root: Path, ref: str, path: str) -> str | None:
    result = run_captured(
        ["git", "show", f"{ref}:{path}"],
        cwd=repo_root,
        timeout_seconds=30,
    )
    if not result.ok:
        return None
    return result.stdout


def _read_working_tree_file(repo_root: Path, path: str) -> str | None:
    abs_path = repo_root / path
    try:
        return abs_path.read_text(encoding="utf-8", errors="surrogateescape")
    except (OSError, UnicodeDecodeError):
        return None


def _build_symbol_maps(
    run_captured: Any, repo_root: Path, base: str, changed_files: list[str]
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    base_maps: dict[str, dict[str, str]] = {}
    head_maps: dict[str, dict[str, str]] = {}

    for path in changed_files:
        base_source = _git_show_file(run_captured, repo_root, base, path)
        if base_source is not None:
            try:
                base_maps[path] = extract_symbols(base_source, filename=path)
            except SyntaxError:
                base_maps[path] = {}
        else:
            base_maps[path] = {}

        head_source = _read_working_tree_file(repo_root, path)
        if head_source is not None:
            try:
                head_maps[path] = extract_symbols(head_source, filename=path)
            except SyntaxError:
                head_maps[path] = {}
        else:
            head_maps[path] = {}

    return base_maps, head_maps


def _merge_unchanged_src_symbols(
    base_maps: dict[str, dict[str, str]],
    head_maps: dict[str, dict[str, str]],
    repo_root: Path,
    changed_files: list[str],
) -> None:
    changed_set = set(changed_files)
    src_root = repo_root / "src"
    if not src_root.is_dir():
        return
    for py_file in src_root.rglob("*.py"):
        rel = py_file.relative_to(repo_root).as_posix()
        if rel in changed_set:
            continue
        if _is_under_excluded_dir(py_file.relative_to(repo_root).parts):
            continue
        source = _read_working_tree_file(repo_root, rel)
        if source is None:
            continue
        try:
            syms = extract_symbols(source, filename=rel)
        except SyntaxError:
            continue
        base_maps.setdefault(rel, syms)
        head_maps.setdefault(rel, syms)


def _is_under_excluded_dir(rel_parts: tuple[str, ...]) -> bool:
    _EXCLUDED = frozenset({".venv", ".git", "__pycache__", "build", "dist"})
    return any(part in _EXCLUDED for part in rel_parts[:-1])


def _generate_shim_files(moved: list, repo_root: Path, out_dir: str) -> list[str]:
    by_facade: dict[str, list] = {}
    for sym in moved:
        by_facade.setdefault(sym.source_file, []).append(sym)

    written: list[str] = []
    dest_root = repo_root / out_dir
    for facade_path, syms in by_facade.items():
        shim_source = generate_pep562_shim_source(facade_path, syms)
        out_path = dest_root / facade_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(shim_source, encoding="utf-8")
        written.append(facade_path)
    return written


def run_ast_equivalence_check_command(
    args: argparse.Namespace,
) -> CommandResult:
    from . import cli

    ctx = cli.bootstrap_command(args, redirect_to_main_worktree=False)
    base = getattr(args, "base", "origin/main")

    changed_files, err = _git_changed_py_files(cli.run_captured, ctx.repo_root, base)
    if err is not None:
        return CommandResult(
            False,
            f"ast-equivalence-check: could not run git diff against {base}: {err}",
            {"base": base},
        )

    base_maps, head_maps = _build_symbol_maps(cli.run_captured, ctx.repo_root, base, changed_files)

    moved = derive_moved_symbols(base_maps, head_maps)

    _merge_unchanged_src_symbols(base_maps, head_maps, ctx.repo_root, changed_files)
    copied = derive_copied_symbols(base_maps, head_maps)

    generated_shims: list[str] = []
    shim_out_dir = getattr(args, "generate_shims", None)
    if shim_out_dir:
        generated_shims = _generate_shim_files(moved, ctx.repo_root, shim_out_dir)

    stale: list[StaleShim] = []
    shim_files = getattr(args, "shim_file", None) or []
    for shim_path in shim_files:
        shim_source = _read_working_tree_file(ctx.repo_root, shim_path)
        if shim_source is None:
            continue
        stale.extend(
            find_stale_facade_shims(
                facade_file=shim_path,
                facade_source=shim_source,
                repo_root=ctx.repo_root,
                exclude_paths=frozenset({shim_path}),
            )
        )

    result = GateResult(
        moved_symbols=tuple(moved),
        stale_shims=tuple(stale),
        base=base,
        copied_symbols=tuple(copied),
    )

    packet = render_review_packet(result)

    import os

    output_path = getattr(args, "output", None)
    if output_path:
        out = ctx.repo_root / output_path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(packet + "\n", encoding="utf-8")

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        try:
            with open(step_summary, "a", encoding="utf-8") as f:
                f.write(packet + "\n")
        except OSError:
            pass

    data: dict[str, Any] = {
        "base": base,
        "changed_files": changed_files,
        "moved_symbols": [
            {
                "name": s.name,
                "source_file": s.source_file,
                "dest_file": s.dest_file,
                "source_class": s.source_class,
                "dest_class": s.dest_class,
                "equivalent": s.equivalent,
            }
            for s in result.moved_symbols
        ],
        "stale_shims": [
            {
                "name": s.name,
                "facade_module": s.facade_module,
                "facade_file": s.facade_file,
            }
            for s in result.stale_shims
        ],
        "copied_symbols": [
            {
                "name": s.name,
                "source_file": s.source_file,
                "dest_file": s.dest_file,
                "source_class": s.source_class,
                "dest_class": s.dest_class,
                "equivalent": s.equivalent,
            }
            for s in result.copied_symbols
        ],
        "generated_shims": generated_shims,
    }

    eq = len(result.equivalent_moves)
    neq = len(result.non_equivalent_moves)
    cpy_eq = len(result.equivalent_copies)
    cpy_neq = len(result.non_equivalent_copies)
    stale_count = len(result.stale_shims)
    shim_count = len(generated_shims)
    message = (
        f"ast-equivalence-check: {eq} equivalent move(s), "
        f"{neq} non-equivalent move(s), "
        f"{cpy_eq} verbatim copy(ies), {cpy_neq} non-equivalent copy(ies), "
        f"{stale_count} stale shim(s), "
        f"{shim_count} shim(s) generated (diff against {base})"
    )
    return CommandResult(True, message, data)
