from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest
from _src_ast import source_files

TESTS_DIR = Path(__file__).resolve().parent

_RAW_PATCH = re.compile(
    r"setattr\s*\(\s*(?:\w+\s*\.\s*)?Path\s*,\s*['\"]replace['\"]"
    r"|setattr\s*\(\s*['\"][\w.]*\.Path\.replace['\"]"
)
_EXEMPT_FILENAMES = frozenset({"conftest.py"})

_PREFILTER_PATTERN = r"setattr.*replace|replace.*setattr"
_PREFILTER = re.compile(_PREFILTER_PATTERN)


def _raw_patch_lines(source: str) -> list[int]:
    return [n for n, line in enumerate(source.splitlines(), 1) if _RAW_PATCH.search(line)]


def _git_prefilter_lines() -> list[tuple[str, int, str]] | None:
    try:
        proc = subprocess.run(
            [
                "git",
                "grep",
                "-n",
                "-z",
                "-E",
                "--untracked",
                "-e",
                _PREFILTER_PATTERN,
                "--",
                TESTS_DIR.name + "/*.py",
            ],
            cwd=TESTS_DIR.parent,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode == 1:
        return []
    if proc.returncode != 0:
        return None
    return _parse_prefilter_rows(proc.stdout)


def _parse_prefilter_rows(stdout: str) -> list[tuple[str, int, str]]:
    rows = []
    for record in stdout.split("\n"):
        path, sep_path, rest = record.partition("\0")
        lineno, sep_lineno, text = rest.partition("\0")
        if not (sep_path and sep_lineno and lineno.isdigit()):
            continue
        rows.append((path, int(lineno), text.removesuffix("\r")))
    return rows


def _disk_scan_lines() -> Iterator[tuple[str, int, str]]:
    for file in source_files(TESTS_DIR):
        rel = file.relative_to(TESTS_DIR.parent).as_posix()
        for lineno, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
            yield rel, lineno, line


def _scan_rows() -> Iterable[tuple[str, int, str]]:
    rows = _git_prefilter_lines()
    if rows is None:
        rows = _disk_scan_lines()
    return rows


def _offenders(rows: Iterable[tuple[str, int, str]]) -> list[str]:
    return [
        f"{rel}:{lineno}"
        for rel, lineno, line in rows
        if rel.rsplit("/", 1)[-1] not in _EXEMPT_FILENAMES and _RAW_PATCH.search(line)
    ]


def test_guard_detects_each_raw_spelling() -> None:
    attr = "Path, " + '"replace"'
    string_target = '"pathlib.Path.replace"'
    spellings = [
        f"monkeypatch.setattr({attr}, fake)",
        f"monkeypatch.setattr(pathlib.{attr}, fake)",
        f"patch.setattr( {attr} , fake)",
        f"monkeypatch.setattr({string_target}, fake)",
    ]
    for spelling in spellings:
        assert _raw_patch_lines(spelling) == [1]
        assert _PREFILTER.search(spelling)
    assert _raw_patch_lines('monkeypatch.setattr(Path, "unlink", fake)') == []
    assert _raw_patch_lines("patch_path_replace(fake, scope=tmp_path)") == []


def test_git_prefilter_is_not_vacuous() -> None:
    rows = _git_prefilter_lines()
    if rows is None:
        pytest.skip("git cannot scan this tree; the guard takes the read-all path")
    assert any(rel.endswith("/conftest.py") for rel, _, _ in rows)


@pytest.mark.parametrize(
    "boundary",
    ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r"],
)
def test_prefilter_rows_split_records_on_lf_only(boundary: str) -> None:
    banned = "monkeypatch.setattr(" + "Path, " + '"replace"' + ", fake)"
    text = f"prefix{boundary}{banned}"
    rows = _parse_prefilter_rows(f"tests/t_mod.py\0{7}\0{text}\n")
    assert rows == [("tests/t_mod.py", 7, text)]
    assert _RAW_PATCH.search(rows[0][2])


def test_prefilter_rows_strip_crlf_line_endings() -> None:
    rows = _parse_prefilter_rows("tests/t_mod.py\0" + "3\0line text\r\n")
    assert rows == [("tests/t_mod.py", 3, "line text")]


def test_disk_fallback_covers_the_same_lines_and_offenders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    git_rows = _git_prefilter_lines()
    if git_rows is None:
        pytest.skip("git cannot scan this tree")
    monkeypatch.setattr(sys.modules[__name__], "_git_prefilter_lines", lambda: None)
    fallback_rows = list(_scan_rows())
    assert {(rel, n) for rel, n, _ in git_rows} <= {(rel, n) for rel, n, _ in fallback_rows}
    assert _offenders(fallback_rows) == _offenders(git_rows)


def test_no_raw_class_wide_path_replace_patch_in_tests() -> None:
    offenders = _offenders(_scan_rows())
    assert not offenders, (
        "raw class-wide Path.replace patch bypasses the scoped helper "
        "patch_path_replace (issue #2290):\n  " + "\n  ".join(offenders)
    )
