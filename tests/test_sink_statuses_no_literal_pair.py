from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest
from _src_ast import parsed

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "charlie_work"

_FORBIDDEN_PAIR = frozenset({"escalated", "blocked"})
_ALLOWED_BASENAMES = frozenset({"state.py"})

_RETIRED_MODULES: tuple[str, ...] = (
    "devin_terminal_record.py",
    "github_capabilities/legacy_run.py",
    "github_transport/legacy_argv.py",
    "orchestration/local_gate_infra_relaunch.py",
    "reconcile_salvage.py",
    "reconcile_worker_sweep.py",
)


def _literal_pair_findings(path: Path) -> list[int]:
    tree = parsed(path)
    findings: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            continue
        elts = node.elts
        if len(elts) != 2:
            continue
        if not all(isinstance(elt, ast.Constant) and isinstance(elt.value, str) for elt in elts):
            continue
        values = frozenset(elt.value for elt in elts)  # type: ignore[union-attr]
        if values == _FORBIDDEN_PAIR:
            findings.append(node.lineno)
    return findings


def _source_files() -> list[Path]:
    return sorted(SRC_ROOT.rglob("*.py"))


def _sink_scan_files() -> list[Path]:
    return [*_source_files(), *(SRC_ROOT / rel for rel in _RETIRED_MODULES)]


@pytest.mark.parametrize(
    "path",
    _sink_scan_files(),
    ids=lambda p: str(p.relative_to(SRC_ROOT)),
)
def test_no_hardcoded_escalated_blocked_pair(path: Path) -> None:
    if not path.exists():
        rel = path.relative_to(SRC_ROOT).as_posix()
        pytest.skip(f"{rel} retired; id kept for the collect-only gate")
    if path.name in _ALLOWED_BASENAMES:
        pytest.skip(f"{path.name} defines SINK_STATUSES itself")
    findings = _literal_pair_findings(path)
    assert not findings, (
        f"{path.relative_to(REPO_ROOT)} hand-spells the escalated/blocked pair "
        f"as a literal at line(s) {findings} -- derive from "
        f"charlie_work.state.SINK_STATUSES instead (issue #1765 finding 4)"
    )


def test_retired_module_id_is_a_skipped_leaf(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "_RETIRED_MODULES", ("retired/gone.py",))
    assert _sink_scan_files()[-1] == SRC_ROOT / "retired/gone.py"
    with pytest.raises(pytest.skip.Exception, match="retired"):
        test_no_hardcoded_escalated_blocked_pair(SRC_ROOT / "retired/gone.py")


def test_guard_catches_a_reintroduced_literal(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        'STATUS = "blocked"\n'
        "\n"
        "def f(status):\n"
        '    return status not in ("escalated", "blocked")\n',
        encoding="utf-8",
    )
    assert _literal_pair_findings(sample) == [4]


def test_guard_ignores_prose_mentioning_the_pair(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "def f():\n"
        '    """Selection query: status in ("escalated", "blocked").\n'
        "    # not a real comment, just prose inside the docstring\n"
        '    """\n'
        "    return None\n",
        encoding="utf-8",
    )
    assert _literal_pair_findings(sample) == []
