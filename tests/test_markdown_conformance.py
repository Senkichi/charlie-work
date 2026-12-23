from __future__ import annotations

import ast
from pathlib import Path
from typing import Protocol

import pytest
from _src_ast import parsed

from _heartbeat_check_fixtures import _load_heartbeat_check
from charlie_work import markdown_fence
from markdown_conformance_cases import CASES, ConformanceCase


class _Scanner(Protocol):
    def __call__(self, text: str, *, max_indent: int | None = 3) -> object: ...


@pytest.fixture(scope="module")
def hb():
    return _load_heartbeat_check()


@pytest.fixture(params=["markdown_fence.scan", "heartbeat_check._scan_markdown_structure"])
def scan(request: pytest.FixtureRequest, hb: object) -> _Scanner:
    if request.param == "markdown_fence.scan":
        return markdown_fence.scan
    return hb._scan_markdown_structure  # type: ignore[attr-defined]


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
def test_conformance(case: ConformanceCase, scan: _Scanner) -> None:
    structure = scan(case.markdown)

    assert structure.fenced_line_spans == case.fenced_line_spans, (
        f"{case.name}: fenced_line_spans mismatch"
    )
    assert tuple(sorted(structure.quoted_lines)) == case.quoted_lines, (
        f"{case.name}: quoted_lines mismatch"
    )
    assert structure.heading_lines == case.heading_lines, f"{case.name}: heading_lines mismatch"


def test_conformance_table_is_not_vacuous() -> None:
    assert len(CASES) >= 14


def test_both_implementations_are_independent_objects(hb: object) -> None:
    assert hb._scan_markdown_structure is not markdown_fence.scan


def test_heartbeat_check_never_imports_markdown_fence() -> None:
    scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
    offenders: list[str] = []
    for script in sorted(scripts_dir.glob("*.py")):
        tree = parsed(script)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                names = [base] + [f"{base}.{alias.name}" for alias in node.names]
            else:
                continue
            if any("markdown_fence" in name for name in names):
                offenders.append(f"{script.name}:{node.lineno}")
    assert offenders == []


def test_fence_inside_blockquote_is_a_documented_gap(scan: _Scanner) -> None:
    structure = scan("> ```\n> x\n> ```\n")

    assert structure.fenced_line_spans == ()
    assert tuple(sorted(structure.quoted_lines)) == (0, 1, 2)


_TolerantCase = tuple[str, str, tuple[tuple[int, int], ...], tuple[int, ...], tuple[int, ...]]

_TOLERANT_CASES: tuple[_TolerantCase, ...] = (
    ("numbered_step_fence", "1. step\n\n    ```\n    code\n    ```\n", ((2, 5),), (), ()),
    ("tab_fence_under_bullet", "- ex:\n\t```\n\tcode\n\t```\n", ((1, 4),), (), ()),
    ("nested_quote", "- note\n\n    > quoted\n", (), (2,), ()),
    ("tab_quote", "- note\n\t> quoted\n", (), (1,), ()),
    ("heading_stays_strict", "    # nope\n# yes\n", (), (), (1,)),
    ("deep_closer", "```\ncode\n        ```\nafter\n", ((0, 3),), (), ()),
    ("short_closer_unclosed", "````\ncode\n```\n", ((0, 3),), (), ()),
)


@pytest.mark.parametrize("case", _TOLERANT_CASES, ids=[case[0] for case in _TOLERANT_CASES])
def test_conformance_tolerant_mode(case: _TolerantCase, scan: _Scanner) -> None:
    name, markdown, fenced, quoted, headings = case
    structure = scan(markdown, max_indent=None)

    assert structure.fenced_line_spans == fenced, f"{name}: fenced_line_spans mismatch"
    assert tuple(sorted(structure.quoted_lines)) == quoted, f"{name}: quoted_lines mismatch"
    assert structure.heading_lines == headings, f"{name}: heading_lines mismatch"


def test_conformance_tolerant_mode_differs_from_strict_where_it_should(scan: _Scanner) -> None:
    for name, markdown, fenced, quoted, _headings in _TOLERANT_CASES:
        if name in {"heading_stays_strict", "short_closer_unclosed"}:
            continue
        strict = scan(markdown)
        assert (strict.fenced_line_spans, tuple(sorted(strict.quoted_lines))) != (
            fenced,
            quoted,
        ), name
