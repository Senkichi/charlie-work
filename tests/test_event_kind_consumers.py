from __future__ import annotations

from pathlib import Path

import pytest

from _dws_emit_scan import is_decide_module
from _event_kind_scan import Report, _analyze, _parse_marker, _scan_emit_sites

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "charlie_work"
TESTS_DIR = REPO_ROOT / "tests"
HEARTBEAT = (
    REPO_ROOT / "scripts" / "heartbeat_check.py",
    REPO_ROOT / "scripts" / "heartbeat_event_alarms.py",
)


@pytest.fixture(scope="module")
def _real_tree_report() -> Report:
    return _analyze(SRC, TESTS_DIR, HEARTBEAT)


def test_the_extractor_actually_reaches_things(_real_tree_report: Report) -> None:
    report = _real_tree_report
    assert len(report.emitted_kinds) > 100, (
        f"emitted-kind extraction found only {len(report.emitted_kinds)} kinds -- "
        "the AST walk is broken"
    )
    required = {
        "loop_started",
        "loop_completed",
        "fleet_pass_config_error",
        "review_verdict_missed",
        "self_deploy_failed",
        "self_deploy_succeeded",
    }
    missing = required - report.emitted_kinds
    assert not missing, f"canary kinds not found by the extractor: {sorted(missing)}"


def test_every_emitted_kind_is_consumed_or_declared(
    _real_tree_report: Report, request: object
) -> None:
    report = _real_tree_report

    if report.unaccounted:
        lines = []
        for entry in report.unaccounted:
            where = "; ".join(f"{s.path}:{s.lineno}" for s in entry.sites) or "<no emission site>"
            lines.append(f"  {entry.kind} (emitted at {where})")
        assert False, (
            "event kind(s) emitted with no consumer and no marker -- add a consumer "
            "(query_events/the heartbeat scripts/a test), or mark the emission site "
            "`# event-consumer: audit-only <reason>` or `# event-consumer: pending #NNNN`:\n"
            + "\n".join(lines)
        )

    if report.unmarked_dynamic:
        lines = [
            f"  {u.site.path}:{u.site.lineno} in {u.site.scope}() -- kind expression "
            f"`{u.site.kind_source}` is not a string literal (variable/f-string/call); "
            "dynamic kinds escape the registry and MUST carry a "
            "`# event-consumer:` marker"
            for u in report.unmarked_dynamic
        ]
        assert False, "non-literal kind argument(s) without a marker:\n" + "\n".join(lines)

    if report.orphan_markers:
        lines = [f"  {path}:{lineno}" for path, lineno in report.orphan_markers]
        assert False, (
            "`# event-consumer:` marker(s) decorate no real emission site (marker rot -- "
            "the emission was removed/moved, or the marker was misplaced):\n" + "\n".join(lines)
        )

    if report.invalid_markers:
        lines = [f"  {path}:{lineno}: {error}" for path, lineno, error in report.invalid_markers]
        assert False, "invalid `# event-consumer:` marker(s):\n" + "\n".join(lines)

    assert not report.pending, (
        "event kind(s) carry a `pending #NNNN` marker -- resolve the tracking "
        "issue by adding a real consumer instead of leaving the marker: "
        f"{[(p.kind, p.issue) for p in report.pending]}"
    )


def test_extracted_alarms_module_consumers_are_scanned(_real_tree_report: Report) -> None:
    report = _real_tree_report
    moved_kinds = {
        "ci_headroom_unavailable",
        "draft_pr_blocked",
        "infra_blocked_escalated",
    }
    unemitted = moved_kinds - set(report.emitted_kinds)
    assert not unemitted, (
        f"kind(s) expected to be emitted from src/ were not extracted: {sorted(unemitted)}"
    )
    missing_literals = moved_kinds - set(report.heartbeat_literals)
    assert not missing_literals, (
        "kind(s) whose heartbeat consumer moved to heartbeat_event_alarms.py are absent "
        "from the scanned heartbeat literals -- the scan is not covering both files: "
        f"{sorted(missing_literals)}"
    )
    demoted = moved_kinds & set(report.test_only_consumed)
    assert not demoted, (
        "kind(s) with a real heartbeat consumer were classified as test-only consumed "
        "-- the heartbeat scan is missing heartbeat_event_alarms.py: "
        f"{sorted(demoted)}"
    )


def test_new_unconsumed_kind_without_marker_fails(tmp_path: Path) -> None:
    module = tmp_path / "src"
    module.mkdir()
    (module / "injected.py").write_text(
        "from .instrumentation import log_event\n\n"
        "def do_thing(path, payload):\n"
        '    log_event(path, "totally_new_kind", payload)\n',
        encoding="utf-8",
    )
    report = _analyze(module, tests_root=None, heartbeat_paths=None)
    assert "totally_new_kind" in report.emitted_kinds
    offending = {u.kind: u for u in report.unaccounted}
    assert "totally_new_kind" in offending, (
        "a brand-new emitted kind with no consumer and no marker must be reported as unaccounted"
    )
    site = offending["totally_new_kind"].sites[0]
    assert site.path == "injected.py"
    assert site.lineno == 4


def test_new_unconsumed_kind_with_marker_is_accepted(tmp_path: Path) -> None:
    module = tmp_path / "src"
    module.mkdir()
    (module / "injected.py").write_text(
        "from .instrumentation import log_event\n\n"
        "def do_thing(path, payload):\n"
        "    log_event(\n"
        '        path, "totally_new_kind", payload  # event-consumer: audit-only test fixture\n'
        "    )\n",
        encoding="utf-8",
    )
    report = _analyze(module, tests_root=None, heartbeat_paths=None)
    assert not report.unaccounted
    assert not report.unmarked_dynamic
    assert not report.orphan_markers


def _sweep_fixture(tmp_path: Path, body: str) -> Path:
    root = tmp_path / "src"
    package = root / "dead_worker_sweep"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "decide_fixture.py").write_text(body, encoding="utf-8")
    return root


def test_sweep_decide_emit_without_consumer_or_marker_fails(tmp_path: Path) -> None:
    root = _sweep_fixture(
        tmp_path,
        "def decide():\n"
        '    return emit("fixture_unconsumed_kind", {})\n'
        "\n"
        "def decide_stalled():\n"
        '    return StateTxn(event_kind="fixture_unconsumed_txn_kind")\n',
    )
    report = _analyze(root, tests_root=None, heartbeat_paths=None)
    offending = {u.kind: u for u in report.unaccounted}
    assert set(offending) == {"fixture_unconsumed_kind", "fixture_unconsumed_txn_kind"}
    assert offending["fixture_unconsumed_kind"].sites[0].lineno == 2


def test_sweep_decide_emit_with_marker_is_accepted(tmp_path: Path) -> None:
    root = _sweep_fixture(
        tmp_path,
        "def decide():\n"
        '    return emit("fixture_unconsumed_kind", {})  # event-consumer: audit-only fixture\n',
    )
    report = _analyze(root, tests_root=None, heartbeat_paths=None)
    assert not report.unaccounted
    assert not report.orphan_markers


def test_emit_outside_a_decide_module_is_not_a_sweep_site(tmp_path: Path) -> None:
    root = _sweep_fixture(tmp_path, "")
    (root / "dead_worker_sweep" / "apply_fixture.py").write_text(
        'def go():\n    return emit("fixture_unconsumed_kind", {})\n', encoding="utf-8"
    )
    assert not _analyze(root, tests_root=None, heartbeat_paths=None).emit_sites


def test_the_real_sweep_decide_modules_yield_emit_sites() -> None:
    sites = [s for s in _scan_emit_sites(SRC) if s.func_name in {"emit", "event_kind"}]
    assert len(sites) > 10, f"only {len(sites)} sweep emit sites found -- the walk is broken"
    assert all(is_decide_module(s.path) for s in sites)


def test_non_literal_kind_argument_without_marker_fails(tmp_path: Path) -> None:
    module = tmp_path / "src"
    module.mkdir()
    (module / "injected.py").write_text(
        "from .instrumentation import log_event\n\n"
        "def do_thing(path, payload, some_dynamic_kind):\n"
        "    log_event(path, some_dynamic_kind, payload)\n",
        encoding="utf-8",
    )
    report = _analyze(module, tests_root=None, heartbeat_paths=None)
    assert len(report.unmarked_dynamic) == 1
    assert report.unmarked_dynamic[0].site.path == "injected.py"
    assert report.unmarked_dynamic[0].site.lineno == 4


def test_non_literal_kind_argument_with_marker_is_accepted(tmp_path: Path) -> None:
    module = tmp_path / "src"
    module.mkdir()
    (module / "injected.py").write_text(
        "from .instrumentation import log_event\n\n"
        "def do_thing(path, payload, some_dynamic_kind):\n"
        "    log_event(  # event-consumer: pending #9999\n"
        "        path, some_dynamic_kind, payload\n"
        "    )\n",
        encoding="utf-8",
    )
    report = _analyze(module, tests_root=None, heartbeat_paths=None)
    assert not report.unmarked_dynamic


def test_marker_grammar_audit_only() -> None:
    marker = _parse_marker(
        '    log_event(path, "x", {})  # event-consumer: audit-only -- forensic record only',
        1,
    )
    assert marker is not None
    assert marker.kind == "audit-only"
    assert marker.valid


def test_marker_grammar_audit_only_without_justification_is_invalid() -> None:
    marker = _parse_marker('    log_event(path, "x", {})  # event-consumer: audit-only', 1)
    assert marker is not None
    assert not marker.valid


def test_marker_grammar_pending_with_issue() -> None:
    marker = _parse_marker('    log_event(path, "x", {})  # event-consumer: pending #123', 1)
    assert marker is not None
    assert marker.kind == "pending"
    assert marker.valid
    assert marker.pending_issue == 123


def test_marker_grammar_pending_without_issue_is_invalid() -> None:
    marker = _parse_marker('    log_event(path, "x", {})  # event-consumer: pending', 1)
    assert marker is not None
    assert not marker.valid


def test_marker_grammar_pointer_form() -> None:
    marker = _parse_marker(
        '    log_event(path, "x", {})  # event-consumer: dashboards.external_widget',
        1,
    )
    assert marker is not None
    assert marker.kind == "pointer"
    assert marker.valid


def test_orphan_marker_on_non_emitting_line_fails(tmp_path: Path) -> None:
    module = tmp_path / "src"
    module.mkdir()
    (module / "injected.py").write_text(
        "x = 1  # event-consumer: audit-only nothing emits here\n",
        encoding="utf-8",
    )
    report = _analyze(module, tests_root=None, heartbeat_paths=None)
    assert ("injected.py", 1) in report.orphan_markers


def test_self_match_is_not_a_consumer(tmp_path: Path) -> None:
    module = tmp_path / "src"
    module.mkdir()
    (module / "injected.py").write_text(
        "from .instrumentation import log_event\n\n"
        "def do_thing(path, payload):\n"
        '    log_event(path, "self_matching_kind", payload)\n'
        '    also_kind = {"self_matching_kind"}\n'
        '    if payload.get("kind") in also_kind:\n'
        "        pass\n",
        encoding="utf-8",
    )
    report = _analyze(module, tests_root=None, heartbeat_paths=None)
    offending = {u.kind for u in report.unaccounted}
    assert "self_matching_kind" in offending, (
        "a same-function 'consumer' occurrence must not exempt a kind from the unaccounted list"
    )


def test_genuine_downstream_consumer_in_a_different_scope_counts(tmp_path: Path) -> None:
    module = tmp_path / "src"
    module.mkdir()
    (module / "emitter.py").write_text(
        "from .instrumentation import log_event\n\n"
        "def do_thing(path, payload):\n"
        '    log_event(path, "genuinely_consumed_kind", payload)\n',
        encoding="utf-8",
    )
    (module / "reader.py").write_text(
        "def check(events):\n"
        '    return [e for e in events if e["kind"] == "genuinely_consumed_kind"]\n',
        encoding="utf-8",
    )
    report = _analyze(module, tests_root=None, heartbeat_paths=None)
    offending = {u.kind for u in report.unaccounted}
    assert "genuinely_consumed_kind" not in offending


def test_subpackage_emit_site_is_seen_without_a_declared_list(tmp_path: Path) -> None:
    module = tmp_path / "src"
    module.mkdir()
    pkg = module / "new_delegate_pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "emitter.py").write_text(
        "from .instrumentation import log_event\n\n"
        "def do_thing(path, payload):\n"
        '    log_event(path, "subpkg_emitted_kind", payload)\n',
        encoding="utf-8",
    )
    report = _analyze(module, tests_root=None, heartbeat_paths=None)
    assert "subpkg_emitted_kind" in report.emitted_kinds
    offending = {u.kind: u for u in report.unaccounted}
    assert "subpkg_emitted_kind" in offending
    assert offending["subpkg_emitted_kind"].sites[0].path == "new_delegate_pkg/emitter.py"


def test_same_basename_in_two_subpackages_attributes_by_relative_path(
    tmp_path: Path,
) -> None:
    module = tmp_path / "src"
    module.mkdir()
    for pkg_name, kind in (("pkg_a", "kind_from_pkg_a"), ("pkg_b", "kind_from_pkg_b")):
        pkg = module / pkg_name
        pkg.mkdir()
        (pkg / "__init__.py").write_text("", encoding="utf-8")
        marker = "  # event-consumer: audit-only test fixture" if pkg_name == "pkg_a" else ""
        (pkg / "emit.py").write_text(
            "from .instrumentation import log_event\n\n"
            "def do_thing(path, payload):\n"
            f'    log_event(path, "{kind}", payload){marker}\n',
            encoding="utf-8",
        )
    report = _analyze(module, tests_root=None, heartbeat_paths=None)
    unaccounted = {u.kind: u for u in report.unaccounted}
    assert "kind_from_pkg_a" not in unaccounted, (
        "pkg_a's own audit-only marker was not honored -- file_markers keyed by "
        "basename let pkg_b's marker map clobber pkg_a's"
    )
    assert "kind_from_pkg_b" in unaccounted
    site = unaccounted["kind_from_pkg_b"].sites[0]
    assert site.path == "pkg_b/emit.py"
