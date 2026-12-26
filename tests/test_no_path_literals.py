from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import pytest
from _src_ast import parsed_source

from charlie_work import layout

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "charlie_work"

_RULE2_SUBSTRINGS = (".var/charlie-work", ".var\\charlie-work")

_RULE1_ALLOWED_BASENAMES = frozenset({"layout.py"})

_RULE2_ALLOWED_BASENAMES = frozenset({"layout.py", "config.py"})


def _all_filename_constants() -> frozenset[str]:
    return frozenset(
        getattr(layout, name)
        for name in dir(layout)
        if name.endswith("_FILENAME")
        and not name.startswith("_")
        and isinstance(getattr(layout, name), str)
    )


def _well_known_path_names() -> frozenset[str]:
    names: set[str] = set(_all_filename_constants())
    names -= set(layout._FILENAME_EXCLUSIONS)
    names.update(layout._ENFORCED_DIRNAMES)
    return frozenset(names)


WELL_KNOWN_PATH_NAMES = _well_known_path_names()


@dataclass(frozen=True)
class Violation:
    rule: str
    filename: str
    lineno: int
    literal: str

    def __str__(self) -> str:
        return f"{self.filename}:{self.lineno}: [{self.rule}] {self.literal!r}"


def _docstring_constant_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def find_violations(
    source: str,
    filename: str,
    *,
    well_known_names: frozenset[str] = WELL_KNOWN_PATH_NAMES,
) -> list[Violation]:
    tree = parsed_source(source, filename)
    docstring_ids = _docstring_constant_ids(tree)
    basename = Path(filename).name

    violations: list[Violation] = []

    if basename not in _RULE1_ALLOWED_BASENAMES:
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                for operand in (node.left, node.right):
                    if (
                        isinstance(operand, ast.Constant)
                        and isinstance(operand.value, str)
                        and operand.value in well_known_names
                    ):
                        violations.append(
                            Violation("rule1", filename, operand.lineno, operand.value)
                        )

    if basename not in _RULE2_ALLOWED_BASENAMES:
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and id(node) not in docstring_ids
                and any(substring in node.value for substring in _RULE2_SUBSTRINGS)
            ):
                violations.append(Violation("rule2", filename, node.lineno, node.value))

    return violations


def _iter_src_files() -> list[Path]:
    return sorted(SRC_ROOT.rglob("*.py"))


def _scan_all_src_files() -> list[Violation]:
    violations: list[Violation] = []
    for path in _iter_src_files():
        source = path.read_text(encoding="utf-8")
        rel = path.relative_to(REPO_ROOT).as_posix()
        violations.extend(find_violations(source, rel))
    return violations


def _format_violations(violations: list[Violation]) -> str:
    lines = "\n".join(f"  {violation}" for violation in violations)
    return f"{len(violations)} violation(s):\n{lines}"


@pytest.fixture(scope="module")
def all_src_violations() -> list[Violation]:
    return _scan_all_src_files()


def test_find_violations_flags_rule1_hardcoded_path_join() -> None:
    dirty = (
        'from pathlib import Path\n\ndef f(root: Path) -> Path:\n    return root / "worktrees"\n'
    )
    violations = find_violations(dirty, "dirty_example.py")
    assert len(violations) == 1
    assert violations[0].rule == "rule1"
    assert violations[0].literal == "worktrees"
    assert violations[0].lineno == 4


def test_find_violations_flags_rule2_hardcoded_default_state_dir() -> None:
    dirty = 'STATE_DIR = ".var/charlie-work"\n'
    violations = find_violations(dirty, "dirty_example.py")
    assert len(violations) == 1
    assert violations[0].rule == "rule2"
    assert violations[0].literal == ".var/charlie-work"
    assert violations[0].lineno == 1


def test_find_violations_flags_rule2_backslash_spelling() -> None:
    dirty = 'STATE_DIR = ".var\\\\charlie-work"\n'
    violations = find_violations(dirty, "dirty_example.py")
    assert len(violations) == 1
    assert violations[0].rule == "rule2"


def test_find_violations_is_silent_on_clean_source() -> None:
    clean = (
        "from pathlib import Path\n"
        "\n"
        "from charlie_work import layout\n"
        "\n"
        "def f(root: Path) -> Path:\n"
        "    return layout.worktrees_dir(root)\n"
    )
    assert find_violations(clean, "clean_example.py") == []


def test_find_violations_exempts_rule2_hit_inside_docstring() -> None:
    documented = (
        'def f(state_dir):\n    """Args:\n        state_dir: e.g. .var/charlie-work\n    """\n'
    )
    assert find_violations(documented, "clean_example.py") == []


def test_find_violations_does_not_exempt_non_docstring_string_literal() -> None:
    not_actually_a_docstring = 'def f():\n    """Real docstring."""\n    ".var/charlie-work"\n'
    violations = find_violations(not_actually_a_docstring, "clean_example.py")
    assert len(violations) == 1
    assert violations[0].literal == ".var/charlie-work"
    assert violations[0].lineno == 3


def test_find_violations_respects_rule1_layout_allowlist() -> None:
    dirty = 'root / "worktrees"\n'
    assert find_violations(dirty, "layout.py") == []


def test_find_violations_respects_rule2_allowlist() -> None:
    dirty = 'STATE_DIR = ".var/charlie-work"\n'
    assert find_violations(dirty, "config.py") == []
    assert find_violations(dirty, "layout.py") == []


def test_well_known_path_names_is_derived_and_nonempty() -> None:
    assert layout.SUPERVISOR_LOCK_FILENAME in WELL_KNOWN_PATH_NAMES
    assert layout.WORKTREES_DIRNAME in WELL_KNOWN_PATH_NAMES
    assert ".var" in WELL_KNOWN_PATH_NAMES


def test_generic_fleet_config_filename_is_not_rule1_enforced() -> None:
    assert layout.GLOBAL_CONFIG_FILENAME == "config.yaml"
    assert layout.GLOBAL_CONFIG_FILENAME not in WELL_KNOWN_PATH_NAMES


def test_filename_sweep_rederives_from_dir_layout(monkeypatch: pytest.MonkeyPatch) -> None:
    probe_value = "synthetic-probe-test.json"

    monkeypatch.setattr(layout, "SYNTHETIC_PROBE_FILENAME", probe_value, raising=False)

    swept = _all_filename_constants()
    assert probe_value in swept, (
        "sweep did not pick up a synthetic *_FILENAME string attribute added "
        "after module load -- the sweep is not re-deriving from dir(layout) "
        "at call time (cached result, wrong suffix filter, or narrowed filter)"
    )

    fresh_well_known = _well_known_path_names()
    assert probe_value in fresh_well_known, (
        "freshly recomputed well-known set does not enforce the synthetic "
        "*_FILENAME constant -- the fail-closed guarantee is broken"
    )

    monkeypatch.setattr(
        layout, "_FILENAME_EXCLUSIONS", (*layout._FILENAME_EXCLUSIONS, probe_value)
    )
    excluded_well_known = _well_known_path_names()
    assert probe_value not in excluded_well_known, (
        "adding the probe to _FILENAME_EXCLUSIONS did not remove it from the "
        "enforced set -- the opt-out mechanism is not live at call time"
    )

    nonstr_value = Path("not-a-str")
    monkeypatch.setattr(layout, "SYNTHETIC_NONSTR_FILENAME", nonstr_value, raising=False)
    swept = _all_filename_constants()
    assert nonstr_value not in swept, (
        "sweep accepted a non-string *_FILENAME attribute -- isinstance filter is dead"
    )

    monkeypatch.setattr(layout, "SYNTHETIC_PROBE_FILE", "wrong-suffix.json", raising=False)
    swept = _all_filename_constants()
    assert "wrong-suffix.json" not in swept, (
        "sweep accepted a non-_FILENAME-suffix attribute -- suffix filter is dead"
    )


def test_generic_runtimepaths_dirnames_are_not_enforced() -> None:
    for dirname in (
        layout.ISSUES_DIRNAME,
        layout.PRS_DIRNAME,
        layout.LOGS_DIRNAME,
        layout.DISPATCHES_DIRNAME,
        layout.REVIEWS_DIRNAME,
        layout.NOTIFY_DIRNAME,
    ):
        assert dirname not in WELL_KNOWN_PATH_NAMES, (
            f"{dirname!r} became enforced; either add it to RuntimePaths-aware "
            "review guidance or remove it from layout._ENFORCED_DIRNAMES"
        )


def test_var_dirname_is_the_sole_guard_for_generic_tailed_paths() -> None:
    pre_refactor_reviews_dir = 'repo_root / ".var" / "charlie-work" / "dispatches" / "reviews"'
    narrowed = frozenset(WELL_KNOWN_PATH_NAMES - {layout._VAR_DIRNAME})

    assert find_violations(pre_refactor_reviews_dir, "probe.py"), (
        "the enforced set no longer catches the pre-refactor _default_reviews_dir "
        "spelling; Rule 1 has a hole"
    )
    assert not find_violations(pre_refactor_reviews_dir, "probe.py", well_known_names=narrowed), (
        "dropping '.var' no longer loses coverage -- if another enforced name now "
        "catches this shape, update this test rather than deleting it"
    )


def test_var_dirname_does_not_false_positive_on_similar_tokens() -> None:
    for clean_sample in (
        'root / ".variables"',
        'p = "somewhere/.various/x"',
        'dirname = ".var"',
        'x = cfg.var / "thing"',
    ):
        assert find_violations(clean_sample, "probe.py") == [], (
            f"false positive on {clean_sample!r}"
        )


def test_no_rule1_hardcoded_well_known_path_segments(
    all_src_violations: list[Violation],
) -> None:
    violations = [v for v in all_src_violations if v.rule == "rule1"]
    assert not violations, _format_violations(violations)


def test_no_rule2_hardcoded_default_state_dir(all_src_violations: list[Violation]) -> None:
    violations = [v for v in all_src_violations if v.rule == "rule2"]
    assert not violations, _format_violations(violations)
