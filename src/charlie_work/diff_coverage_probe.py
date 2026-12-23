from __future__ import annotations

import ast
import fnmatch
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from charlie_work.janitor import iter_diff_files

if TYPE_CHECKING:
    from charlie_work.config import CoverageProbeConfig

logger = logging.getLogger(__name__)

_DEF_LINE_RE = re.compile(r"^\s*(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")


@dataclass(frozen=True)
class BranchCoverageFinding:
    filename: str
    branch_adds: int
    test_adds: int
    reason: str


@dataclass(frozen=True)
class UnwiredSymbolFinding:
    symbol: str
    filename: str
    kind: str


@dataclass(frozen=True)
class StaticProbeVerdict:
    branch_findings: tuple[BranchCoverageFinding, ...] = ()
    unwired_findings: tuple[UnwiredSymbolFinding, ...] = ()
    warnings: tuple[str, ...] = ()


def _is_test_file(filename: str, config: CoverageProbeConfig) -> bool:
    return any(fnmatch.fnmatch(filename, glob) for glob in config.test_path_globs)


def _is_exempt_file(filename: str, config: CoverageProbeConfig) -> bool:
    return any(fnmatch.fnmatch(filename, glob) for glob in config.exempt_path_globs)


def _added_lines(hunk_lines: Sequence[str], config: CoverageProbeConfig) -> list[str]:
    out: list[str] = []
    for line in hunk_lines:
        if not line.startswith("+") or line.startswith("+++"):
            continue
        stripped = line[1:].strip()
        if not stripped:
            continue
        if any(stripped.startswith(prefix) for prefix in config.comment_prefixes):
            continue
        out.append(line[1:])
    return out


def check_branch_coverage(
    diff: str, config: CoverageProbeConfig
) -> tuple[BranchCoverageFinding, ...]:
    branch_by_file: dict[str, int] = {}
    test_adds_total = 0

    for filename, _is_new_file, hunk_lines in iter_diff_files(diff):
        if _is_exempt_file(filename, config):
            continue
        added = _added_lines(hunk_lines, config)
        if _is_test_file(filename, config):
            for line in added:
                if any(marker in line for marker in config.assertion_markers):
                    test_adds_total += 1
                elif config.test_function_prefix and line.lstrip().startswith(
                    config.test_function_prefix
                ):
                    test_adds_total += 1
            continue
        branch_adds = sum(
            1 for line in added if any(token in line for token in config.branch_tokens)
        )
        if branch_adds:
            branch_by_file[filename] = branch_adds

    total_branch_adds = sum(branch_by_file.values())
    if not total_branch_adds:
        return ()

    if test_adds_total == 0:
        return tuple(
            BranchCoverageFinding(filename, branch_adds, test_adds_total, "no_test_adds")
            for filename, branch_adds in branch_by_file.items()
        )

    ratio = total_branch_adds / test_adds_total
    if ratio > config.branch_to_assert_ratio_threshold:
        return tuple(
            BranchCoverageFinding(filename, branch_adds, test_adds_total, "ratio_exceeded")
            for filename, branch_adds in branch_by_file.items()
        )
    return ()


def _reconstruct_new_text(hunk_lines: Sequence[str]) -> str:
    out: list[str] = []
    for line in hunk_lines:
        if line.startswith("@@"):
            continue
        if line.startswith("-") and not line.startswith("---"):
            continue
        if line.startswith("+") and not line.startswith("+++"):
            out.append(line[1:])
        elif line.startswith(" "):
            out.append(line[1:])
    return "\n".join(out)


def _new_top_level_defs(hunk_lines: Sequence[str]) -> list[tuple[str, str]]:
    added_names: set[str] = set()
    for line in hunk_lines:
        if not line.startswith("+") or line.startswith("+++"):
            continue
        match = _DEF_LINE_RE.match(line[1:])
        if match:
            added_names.add(match.group(1))
    if not added_names:
        return []

    try:
        tree = ast.parse(_reconstruct_new_text(hunk_lines))
    except SyntaxError:
        return []

    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in added_names:
            found.append((node.name, "function"))
        elif isinstance(node, ast.ClassDef) and node.name in added_names:
            found.append((node.name, "class"))
    return found


def _is_definition_line(line: str, symbol: str) -> bool:
    match = _DEF_LINE_RE.match(line)
    return bool(match and match.group(1) == symbol)


def _word_match(symbol: str, line: str) -> bool:
    return re.search(rf"\b{re.escape(symbol)}\b", line) is not None


def _collect_repo_referenced_names(repo_root: Path) -> tuple[set[str], tuple[str, ...]]:
    names: set[str] = set()
    failures: list[str] = []
    src_dir = repo_root / "src"
    if not src_dir.is_dir():
        return names, ()
    for path in sorted(src_dir.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            try:
                failures.append(str(path.relative_to(repo_root)).replace("\\", "/"))
            except ValueError:
                failures.append(str(path))
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
    return names, tuple(failures)


def check_unwired_symbols(
    diff: str, repo_root: Path, config: CoverageProbeConfig
) -> tuple[tuple[UnwiredSymbolFinding, ...], tuple[str, ...]]:
    candidates: list[tuple[str, str, str]] = []
    for filename, _is_new_file, hunk_lines in iter_diff_files(diff):
        if _is_test_file(filename, config) or _is_exempt_file(filename, config):
            continue
        for name, kind in _new_top_level_defs(hunk_lines):
            if name.startswith(config.private_name_prefix):
                continue
            candidates.append((name, filename, kind))

    if not candidates:
        return (), ()

    src_refs: set[str] = set()
    test_refs: set[str] = set()
    for filename, _is_new_file, hunk_lines in iter_diff_files(diff):
        is_test = _is_test_file(filename, config)
        for line in _added_lines(hunk_lines, config):
            for symbol, def_filename, _kind in candidates:
                if def_filename == filename and _is_definition_line(line, symbol):
                    continue
                if _word_match(symbol, line):
                    (test_refs if is_test else src_refs).add(symbol)

    repo_names, warnings = _collect_repo_referenced_names(repo_root)

    findings: list[UnwiredSymbolFinding] = []
    for symbol, filename, kind in candidates:
        if symbol in src_refs or symbol in repo_names:
            continue
        if symbol not in test_refs:
            continue
        findings.append(UnwiredSymbolFinding(symbol, filename, kind))

    return tuple(findings), warnings


def run_static_probe(
    diff: str, repo_root: Path, config: CoverageProbeConfig
) -> StaticProbeVerdict:
    warnings: list[str] = []
    branch_findings: tuple[BranchCoverageFinding, ...] = ()
    unwired_findings: tuple[UnwiredSymbolFinding, ...] = ()

    try:
        branch_findings = check_branch_coverage(diff, config)
    except Exception as exc:
        logger.warning("static probe: branch-coverage heuristic failed: %s", exc)
        warnings.append(f"static probe degraded: branch-coverage heuristic failed: {exc}")

    if config.check_unwired_symbols:
        try:
            unwired_findings, unwired_warnings = check_unwired_symbols(diff, repo_root, config)
            warnings.extend(unwired_warnings)
        except Exception as exc:
            logger.warning("static probe: unwired-symbol probe failed: %s", exc)
            warnings.append(f"static probe degraded: unwired-symbol probe failed: {exc}")

    return StaticProbeVerdict(branch_findings, unwired_findings, tuple(warnings))
