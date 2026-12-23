from __future__ import annotations

import ast
from pathlib import Path

import pytest

from _instrumentation_kind_scanner import (
    _call_node_for,
    _has_explicit_level,
    _scan_event_kinds,
    _scan_sweep_append_kinds,
    _scan_tree,
)


def test_emit_kind_text_prefilter_finds_every_emit_spelling(tmp_path: Path) -> None:
    sources = {
        "log.py": "def emit(state):\n    log_event(state, 'k_log', {})\n",
        "append.py": "def emit(data):\n    append_event(data, 'k_append', {})\n",
        "record.py": (
            "def emit(write_gate, state):\n    write_gate.record_event(state, 'k_record', {})\n"
        ),
        "underscore_record.py": (
            "class C:\n"
            "    def emit(self, state):\n"
            "        self._record_event(state, 'k_underscore', {})\n"
        ),
        "rework.py": (
            "class C:\n"
            "    def emit(self, pr, issue, decision, summary):\n"
            "        self._route_to_rework(pr, issue, decision, summary, 'k_rework')\n"
        ),
    }
    for filename, source in sources.items():
        (tmp_path / filename).write_text(source, encoding="utf-8")

    used, unresolved = _scan_event_kinds(tmp_path)

    assert used == {"k_log", "k_append", "k_record", "k_underscore", "k_rework"}
    assert not unresolved


def test_emit_kind_text_prefilter_reads_each_file_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import _instrumentation_kind_scanner as scanner

    (tmp_path / "plain.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "emit.py").write_text(
        "def emit(state):\n    log_event(state, 'k', {})\n", encoding="utf-8"
    )
    calls: list[Path] = []
    real_source_text = scanner.source_text

    def counting(path: Path) -> str:
        calls.append(path)
        return real_source_text(path)

    monkeypatch.setattr(scanner, "source_text", counting)
    used, unresolved = scanner._scan_event_kinds(tmp_path)

    assert used == {"k"}
    assert not unresolved
    assert len(calls) == len(set(calls)) == 2


def test_sweep_append_kind_scan_flags_unresolvable_element_not_silently_dropped(
    tmp_path: Path,
) -> None:
    (tmp_path / "fixture.py").write_text(
        "def _append(kind_choice):\n    sweep_events.append((kind_choice(), {'x': 1}))\n",
        encoding="utf-8",
    )
    found, unresolved = _scan_sweep_append_kinds(tmp_path)
    assert not found
    assert unresolved, "unresolvable sweep_events.append kind element was silently dropped"
    assert "kind_choice()" in unresolved[0]


def test_scanner_module_constant_with_unresolvable_value_not_silently_dropped() -> None:
    source = (
        "if _flag():\n"
        "    KIND = 'kind_a'\n"
        "else:\n"
        "    KIND = _compute_kind()\n\n\n"
        "def emit():\n    log_event(state_path, KIND, {})\n"
    )
    tree = ast.parse(source)
    used, unresolved = _scan_tree(tree, "fixture.py")
    assert not used, f"expected no resolvable kinds (one branch is unresolvable), got {used}"
    assert unresolved, (
        "module constant with a mixed resolvable/unresolvable value was dropped (#1029)"
    )


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            "def emit(kind):\n    log_event(state_path, kind, {})\n",
            id="bare-variable",
        ),
        pytest.param(
            "def emit(suffix):\n    log_event(state_path, f'job_{suffix}', {})\n",
            id="f-string-with-unresolvable-interpolation",
        ),
        pytest.param(
            "def emit(a, b):\n    log_event(state_path, a if _flag() else b, {})\n",
            id="conditional-expression-with-nonliteral-branches",
        ),
        pytest.param(
            "def emit(k):\n    log_event(state_path, kind=k, payload={})\n",
            id="keyword-passed-kind-argument",
        ),
        pytest.param(
            "def emit(kind, flag):\n    if flag:\n        kind = 'kind_a'\n    log_event(state_path, kind, {})\n",
            id="parameter-reassigned-on-one-branch-only",
        ),
    ],
)
def test_scanner_flags_unresolved_nonliteral_kind_forms(source: str) -> None:
    tree = ast.parse(source)
    used, unresolved = _scan_tree(tree, "fixture.py")
    assert not used, f"expected no resolvable kinds for a non-literal form, got {used}"
    assert unresolved, "non-literal kind form was silently dropped instead of flagged (#995)"


@pytest.mark.parametrize(
    "source,expected",
    [
        pytest.param(
            "def emit():\n    log_event(state_path, 'plain_kind', {})\n",
            {"plain_kind"},
            id="literal",
        ),
        pytest.param(
            "def emit(flag):\n    log_event(state_path, 'kind_a' if flag else 'kind_b', {})\n",
            {"kind_a", "kind_b"},
            id="ternary-of-literals",
        ),
        pytest.param(
            "def emit(flag):\n"
            "    if flag:\n"
            "        kind = 'kind_a'\n"
            "    else:\n"
            "        kind = 'kind_b'\n"
            "    log_event(state_path, kind, {})\n",
            {"kind_a", "kind_b"},
            id="multi-branch-local-assignment",
        ),
        pytest.param(
            "KIND = 'module_kind'\n\n\ndef emit():\n    log_event(state_path, KIND, {})\n",
            {"module_kind"},
            id="module-level-constant",
        ),
        pytest.param(
            "def emit(flag):\n"
            "    kind = 'kind_a' if flag else 'kind_b'\n"
            "    log_event(state_path, f'{kind}_sweep', {})\n",
            {"kind_a_sweep", "kind_b_sweep"},
            id="f-string-with-resolvable-interpolation",
        ),
    ],
)
def test_scanner_resolves_provably_finite_nonliteral_kind_forms(
    source: str, expected: set[str]
) -> None:
    tree = ast.parse(source)
    used, unresolved = _scan_tree(tree, "fixture.py")
    assert used == expected
    assert not unresolved


def test_scanner_accepts_explicit_level_without_requiring_kind_resolution() -> None:
    source = (
        "def emit(dynamic_kind):\n    log_event(state_path, dynamic_kind, {}, level='warning')\n"
    )
    tree = ast.parse(source)
    used, unresolved = _scan_tree(tree, "fixture.py")
    assert not used
    assert not unresolved


@pytest.mark.parametrize(
    "source,expected",
    [
        pytest.param(
            "def emit():\n    log_event(state_path, 'k', {}, level='warning')\n",
            True,
            id="literal-str-only",
        ),
        pytest.param(
            "def emit(cond):\n"
            "    log_event(state_path, 'k', {}, level='warning' if cond else None)\n",
            False,
            id="str-or-none-conditional",
        ),
        pytest.param(
            "def emit():\n    log_event(state_path, 'k', {}, level=None)\n",
            False,
            id="plain-none",
        ),
        pytest.param(
            "def emit():\n    log_event(state_path, 'k', {}, level=_compute_level())\n",
            False,
            id="call-node",
        ),
        pytest.param(
            "def emit(lvl):\n    log_event(state_path, 'k', {}, level=lvl)\n",
            False,
            id="name-variable",
        ),
    ],
)
def test_has_explicit_level_fails_closed_on_none_admitting_expressions(
    source: str, expected: bool
) -> None:
    call, local_assigns, local_params = _call_node_for(source)
    assert _has_explicit_level(call, local_assigns, {}, local_params) is expected


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            "def emit(app):\n    app.write_gate.log_event('lit_kind', {'x': 1})\n",
            id="app.write_gate-attribute",
        ),
        pytest.param(
            "class C:\n    def emit(self):\n        self.write_gate.log_event('lit_kind', {})\n",
            id="self.write_gate-attribute",
        ),
        pytest.param(
            "def emit(write_gate):\n    write_gate.log_event('lit_kind', {})\n",
            id="bare-write_gate-name",
        ),
        pytest.param(
            "def emit(ctx):\n    ctx.write_gate.log_event('lit_kind', {})\n",
            id="ctx.write_gate-attribute",
        ),
        pytest.param(
            "def emit(gate):\n    gate.log_event(kind='lit_kind', payload={})\n",
            id="kind-by-keyword-any-receiver",
        ),
    ],
)
def test_scanner_resolves_write_gate_log_event_kind(source: str) -> None:
    tree = ast.parse(source)
    used, unresolved = _scan_tree(tree, "fixture.py")
    assert used == {"lit_kind"}
    assert not unresolved


def test_scanner_still_flags_dynamic_write_gate_log_event_kind() -> None:
    source = (
        "def emit(write_gate, suffix):\n    write_gate.log_event(f'kind_{suffix}', {'x': 1})\n"
    )
    tree = ast.parse(source)
    used, unresolved = _scan_tree(tree, "fixture.py")
    assert not used
    assert len(unresolved) == 1
    assert unresolved[0].source == "f'kind_{suffix}'"


@pytest.mark.parametrize(
    "source,expected",
    [
        pytest.param(
            "def emit():\n    log_event(state_path, 'lit_kind', {})\n",
            {"lit_kind"},
            id="instrumentation.log_event-slot-1",
        ),
        pytest.param(
            "def emit(mod):\n    mod.log_event(state_path, 'lit_kind', {})\n",
            {"lit_kind"},
            id="module-attribute-log_event-slot-1",
        ),
        pytest.param(
            "def emit(write_gate, state):\n    write_gate.append_event(state, 'lit_kind', {})\n",
            {"lit_kind"},
            id="write_gate.append_event-slot-1",
        ),
        pytest.param(
            "def emit(write_gate, state):\n    write_gate.record_event(state, 'lit_kind', {})\n",
            {"lit_kind"},
            id="write_gate.record_event-slot-1",
        ),
        pytest.param(
            "class C:\n"
            "    def emit(self, state):\n"
            "        self._record_event(state, 'lit_kind', {})\n",
            {"lit_kind"},
            id="self._record_event-slot-1",
        ),
        pytest.param(
            "class C:\n"
            "    def emit(self, pr, issue, decision, summary):\n"
            "        self._route_to_rework(pr, issue, decision, summary, 'lit_kind')\n",
            {"lit_kind"},
            id="self._route_to_rework-event_kind-slot-4",
        ),
        pytest.param(
            "class C:\n    def emit(self):\n        self._local_gate_event('lit_kind', {})\n",
            {"lit_kind"},
            id="self._local_gate_event-kind-slot-0",
        ),
    ],
)
def test_scanner_derives_kind_slot_from_each_callee_signature(
    source: str, expected: set[str]
) -> None:
    tree = ast.parse(source)
    used, unresolved = _scan_tree(tree, "fixture.py")
    assert used == expected
    assert not unresolved


def test_scanner_exempts_wrapper_call_with_explicit_level() -> None:
    source = (
        "class C:\n"
        "    def emit(self, dynamic_kind):\n"
        "        self._local_gate_event(dynamic_kind, {}, level='warning')\n"
    )
    tree = ast.parse(source)
    used, unresolved = _scan_tree(tree, "fixture.py")
    assert not used
    assert not unresolved
