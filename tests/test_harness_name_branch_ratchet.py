"""Ratchet: branches on a harness name outside the per-harness profile only go down.

Issue #3092. ``AdapterFateProfile`` (``adapter_fate_profile.py``) is where
harness-specific knowledge lives: a caller asks the profile and never names a
harness. Every ``adapter_kind == "devin"`` / ``adapter_kind in
CLAUDE_RECORD_KINDS`` branch elsewhere is one more file a new harness has to
edit (adding opencode touched 18).

This scan counts, per file under ``src/charlie_work``, the comparisons of an
``adapter_kind`` against a harness name or against ``CLAUDE_RECORD_KINDS``.
The profile module, the Adapter modules and the harness registry are exempt:
they are where a harness is allowed to be named. Everything else is pinned in
``PINNED`` and may only go down.

The harness names and the exempt files are derived from the live registry and
module objects, so a new harness or a renamed module cannot silently fall out
of the scan.
"""

from __future__ import annotations

import ast
import io
import itertools
import tokenize
from collections.abc import Iterator
from pathlib import Path

import pytest

try:
    import _tokenize
except ImportError:  # PyPy and Python builds without the private C tokenizer
    _tokenize = None

import charlie_work
from charlie_work import (
    adapter_fate_profile,
    adapters,
    api_worker,
    claude_code,
    devin_shell,
    harnesses,
    opencode_worker,
)
from _src_ast import source_files

PACKAGE_ROOT = Path(charlie_work.__file__).resolve().parent

SUBJECT = "adapter_kind"
RECORD_KINDS = "CLAUDE_RECORD_KINDS"
_SUBJECT_BYTES = SUBJECT.encode("ascii")
assert isinstance(getattr(claude_code, RECORD_KINDS), frozenset)  # the name still exists

# Both spellings name a harness: the registry key ("devin-shell") and the
# ``WorkerView.adapter_kind`` value its sidecars carry ("devin").
HARNESS_NAMES = frozenset(harnesses.HARNESS_REGISTRY) | frozenset(
    capabilities.adapter_kind for capabilities in harnesses.HARNESS_REGISTRY.values()
)

# Where a harness may be named: the profile module, the Adapter modules
# themselves, and the harness registry.
ALLOWED = frozenset(
    Path(module.__file__).resolve().relative_to(PACKAGE_ROOT).as_posix()
    for module in (
        adapter_fate_profile,
        harnesses,
        adapters,
        devin_shell,
        claude_code,
        api_worker,
        opencode_worker,
    )
)

# Harness-name branches left outside the allow-list, by file. Counts may only
# go down: move the question onto ``AdapterFateProfile`` and lower the number
# (or delete the entry at zero). Never raise one and never add a file.
PINNED: dict[str, int] = {
    "dead_worker_sweep/decide_dead_sessions.py": 1,
    "devin_review_resume.py": 1,
    "fleet_dispatch.py": 1,
    "orchestration/helpers_worker.py": 1,
    "worker.py": 7,
    "worker_literal_tmp.py": 1,
}


def _is_subject(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == SUBJECT) or (
        isinstance(node, ast.Attribute) and node.attr == SUBJECT
    )


def _names_a_harness(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str) and node.value in HARNESS_NAMES
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(_names_a_harness(element) for element in node.elts)
    if isinstance(node, ast.Name):
        return node.id == RECORD_KINDS
    if isinstance(node, ast.Attribute):
        return node.attr == RECORD_KINDS
    return False


def _pattern_names_a_harness(pattern: ast.pattern) -> bool:
    if isinstance(pattern, ast.MatchValue):
        return _names_a_harness(pattern.value)
    if isinstance(pattern, ast.MatchOr):
        return any(_pattern_names_a_harness(option) for option in pattern.patterns)
    return False


def _branch_lines(tree: ast.AST) -> list[int]:
    """Line of every comparison of ``adapter_kind`` against a harness name.

    One hit per ``ast.Compare`` (``==``, ``!=``, ``in``, ``not in``, either
    operand order) and one per ``match adapter_kind`` case that names a harness.
    """
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            operands = [node.left, *node.comparators]
            if any(_is_subject(o) for o in operands) and any(
                _names_a_harness(o) for o in operands
            ):
                lines.append(node.lineno)
        elif isinstance(node, ast.Match) and _is_subject(node.subject):
            lines.extend(
                case.pattern.lineno
                for case in node.cases
                if _pattern_names_a_harness(case.pattern)
            )
    return sorted(lines)


_TOKEN = tuple[int, str, tuple[int, int], tuple[int, int], str]
_LOGICAL_LINE = tuple[int, int, str, int, str, bool]
_TOKEN_LAYOUT_IGNORED = frozenset(
    {
        tokenize.ENCODING,
        tokenize.ENDMARKER,
        tokenize.NL,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.COMMENT,
    }
)


def _tokens(source: str) -> Iterator[_TOKEN]:
    """Python tokens in the uniform five-field shape, fastest tokenizer first."""
    if _tokenize is not None:
        try:
            raw = _tokenize.TokenizerIter(io.StringIO(source).readline, extra_tokens=True)
            first = next(raw, None)
        except (AttributeError, TypeError):
            pass
        else:
            if (
                first is not None
                and len(first) == 5
                and isinstance(first[0], int)
                and isinstance(first[1], str)
                and isinstance(first[2], tuple)
            ):
                # Some CPython versions expose the parser's C tokenizer here. It is
                # private, so the shape check above is the compatibility gate;
                # other versions fall back to the documented tokenizer below.
                return itertools.chain((first,), raw)
    return tokenize.generate_tokens(io.StringIO(source).readline)


def _subject_logical_lines(source: str) -> list[_LOGICAL_LINE]:
    """Subject-bearing logical-line spans and their harness-operand hints."""
    logical: list[_LOGICAL_LINE] = []
    start: int | None = None
    first = ""
    first_column = 0
    last = ""
    subject = False
    harness_operand = False
    for token in _tokens(source):
        kind, text, position = token[0], token[1], token[2]
        if kind == tokenize.NEWLINE:
            if start is not None and subject:
                logical.append((start, position[0], first, first_column, last, harness_operand))
            start = None
            first = ""
            first_column = 0
            last = ""
            subject = False
            harness_operand = False
        elif kind in _TOKEN_LAYOUT_IGNORED:
            continue
        else:
            if start is None:
                start = position[0]
                first = text
                first_column = position[1]
            if (kind == tokenize.NAME and text == SUBJECT) or (
                kind == tokenize.STRING and SUBJECT in text
            ):
                subject = True
            if (kind == tokenize.NAME and text == RECORD_KINDS) or kind == tokenize.STRING:
                harness_operand = True
            last = text
    if start is not None and subject:
        logical.append((start, source.count("\n") + 1, first, first_column, last, harness_operand))
    return logical


def _branch_lines_in_source(source: str) -> list[int]:
    """Branch lines in ``source``, parsing only logical lines naming the subject.

    A comparison cannot span logical lines, so each candidate line is a complete
    parse unit. Context-only headers fall back to the whole file; ``elif`` is
    rewritten to ``if`` because the rewrite preserves every expression inside it.
    """
    rows = source.splitlines(keepends=True)
    lines: list[int] = []
    for start, end, first, first_column, last, harness_operand in _subject_logical_lines(source):
        segment = "".join(rows[start - 1 : end])
        if first == "match":
            return _branch_lines(ast.parse(source))
        if not harness_operand:
            continue
        if first in {"case", "except"}:
            return _branch_lines(ast.parse(source))
        if first == "elif":
            segment = segment[:first_column] + "if" + segment[first_column + 4 :]
        first_row = rows[start - 1]
        indent = first_row[: len(first_row) - len(first_row.lstrip(" \t"))]
        wrapped = bool(indent)
        if wrapped:
            segment = "if True:\n" + segment
        if last == ":":
            if not segment.endswith("\n"):
                segment += "\n"
            segment += indent + "    pass\n"
        try:
            tree = ast.parse(segment)
        except SyntaxError:
            return _branch_lines(ast.parse(source))
        offset = start - 1 - int(wrapped)
        lines.extend(line + offset for line in _branch_lines(tree))
    return sorted(lines)


def _sites(root: Path) -> dict[str, list[int]]:
    """``{relative posix path: branch lines}`` for every non-exempt file under ``root``."""
    sites: dict[str, list[int]] = {}
    for path in source_files(root):
        relative = path.relative_to(root).as_posix()
        if relative in ALLOWED:
            continue
        data = path.read_bytes()
        # The ASCII byte filter avoids decoding files the scan never uses; a
        # comparison of ``adapter_kind`` cannot exist without those bytes.
        if _SUBJECT_BYTES not in data:
            continue
        lines = _branch_lines_in_source(data.decode("utf-8"))
        if lines:
            sites[relative] = lines
    return sites


def _violations(sites: dict[str, list[int]], pinned: dict[str, int]) -> list[str]:
    """Every way ``sites`` departs from ``pinned``; empty when they agree exactly."""
    problems: list[str] = []
    for relative in sorted(set(sites) | set(pinned)):
        lines = sites.get(relative, [])
        allowed = pinned.get(relative, 0)
        if len(lines) > allowed:
            problems.append(
                f"{relative}: {len(lines)} harness-name branch(es) at line(s) {lines}, "
                f"pinned at {allowed} -- ask adapter_fate_profile.profile_for(...) "
                "instead of naming a harness (issue #3092)"
            )
        elif len(lines) < allowed:
            problems.append(
                f"{relative}: {len(lines)} harness-name branch(es), pinned at {allowed} -- "
                "lower its PINNED entry (delete it at zero) to lock the improvement in"
            )
    return problems


def test_scan_counts_each_shape_of_harness_name_branch() -> None:
    source = """
if w.adapter_kind == "devin": ...
if "claude-code" != adapter_kind: ...
if w.adapter_kind in CLAUDE_RECORD_KINDS: ...
if capabilities.adapter_kind not in claude_code.CLAUDE_RECORD_KINDS: ...
if view.adapter_kind in ("api", "opencode"): ...
if harness == "x" or adapter_kind == "devin-shell": ...
match w.adapter_kind:
    case "manual" | "command": ...
    case _: ...
"""
    assert _branch_lines(ast.parse(source)) == [2, 3, 4, 5, 6, 7, 9]


def test_scan_ignores_comparisons_that_name_no_harness() -> None:
    source = """
if w.adapter_kind == other.adapter_kind: ...
if w.adapter_kind in REVIEWER_ADAPTER_KINDS: ...
if w.adapter_kind is None: ...
if w.adapter_kind == "not-a-harness": ...
if w.harness == "devin": ...
record = Record(adapter_kind="devin")
match w.adapter_kind:
    case _: ...
"""
    assert _branch_lines(ast.parse(source)) == []


def test_scan_parses_only_logical_lines_containing_the_subject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentinel = "whole-file parse sentinel"
    (tmp_path / "lane.py").write_text(
        f'MARKER = "{sentinel}"\n'
        "def reap(w):\n"
        "    if w is None:\n"
        "        return 0\n"
        "    elif (\n"
        "        w.adapter_kind\n"
        '        == "devin"\n'
        "    ):\n"
        "        return 1\n"
        "    value = adapter_kind\n"
        "    return 0\n",
        encoding="utf-8",
    )
    parsed_sources: list[str] = []
    real_parse = ast.parse

    def recording_parse(source: str, *args: object, **kwargs: object) -> ast.AST:
        parsed_sources.append(source)
        return real_parse(source, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", recording_parse)

    assert _sites(tmp_path) == {"lane.py": [6]}
    assert len(parsed_sources) == 1
    assert sentinel not in parsed_sources[0]


def test_scan_works_without_the_c_tokenizer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(globals(), "_tokenize", None)
    (tmp_path / "lane.py").write_text(
        'def reap(w):\n    return w.adapter_kind == "devin"\n', encoding="utf-8"
    )

    assert _sites(tmp_path) == {"lane.py": [2]}


def test_scan_sees_escaped_and_concatenated_harness_literals(tmp_path: Path) -> None:
    (tmp_path / "lane.py").write_text(
        'if adapter_kind == "dev\\x69n": ...\nif adapter_kind == "claude" "-code": ...\n',
        encoding="utf-8",
    )

    assert _sites(tmp_path) == {"lane.py": [1, 2]}


def test_scan_counts_two_branches_on_one_line(tmp_path: Path) -> None:
    (tmp_path / "lane.py").write_text(
        'if adapter_kind == "devin" or adapter_kind == "api": ...\n', encoding="utf-8"
    )

    assert _sites(tmp_path) == {"lane.py": [1, 1]}


def test_scan_sees_a_match_statement_in_a_source_file(tmp_path: Path) -> None:
    (tmp_path / "lane.py").write_text(
        "def reap(w):\n"
        "    match w.adapter_kind:\n"
        '        case "manual" | "command":\n'
        "            return 1\n"
        "        case _:\n"
        "            return 0\n",
        encoding="utf-8",
    )

    assert _sites(tmp_path) == {"lane.py": [3]}


def test_scan_sees_the_pinned_branches() -> None:
    """Positive control: an empty scan would pass the ratchet vacuously."""
    sites = _sites(PACKAGE_ROOT)
    assert sites, "the scan found no harness-name branch at all"
    assert ALLOWED.isdisjoint(sites)
    assert all((PACKAGE_ROOT / relative).is_file() for relative in ALLOWED)


def test_harness_name_branches_outside_the_profile_only_go_down() -> None:
    problems = _violations(_sites(PACKAGE_ROOT), PINNED)
    assert not problems, "\n  ".join(["harness-name branch ratchet (issue #3092):", *problems])


def test_ratchet_fails_on_a_new_branch_outside_the_allow_list(tmp_path: Path) -> None:
    (tmp_path / "new_lane.py").write_text(
        'def reap(w):\n    if w.adapter_kind == "devin":\n        return 1\n', encoding="utf-8"
    )
    # The same branch inside an exempt file is not counted.
    exempt = Path(adapter_fate_profile.__file__).name
    assert exempt in ALLOWED
    (tmp_path / exempt).write_text(
        'def path(adapter_kind):\n    return adapter_kind == "devin"\n', encoding="utf-8"
    )

    sites = _sites(tmp_path)

    assert sites == {"new_lane.py": [2]}
    # A file with no pin fails outright ...
    assert any("new_lane.py" in problem for problem in _violations(sites, {}))
    # ... and so does one more branch in a file that is already pinned.
    assert _violations({"worker.py": [1] * (PINNED["worker.py"] + 1)}, PINNED)
    # A count that dropped must be locked in, so it cannot drift back up.
    assert _violations({"worker.py": [1] * (PINNED["worker.py"] - 1)}, PINNED)
    assert not _violations({"new_lane.py": [2]}, {"new_lane.py": 1})
