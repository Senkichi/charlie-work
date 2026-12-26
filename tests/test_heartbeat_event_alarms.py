from __future__ import annotations

import ast
import inspect
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from _src_ast import parsed

from charlie_work import heartbeat_alarms as leaf
from _heartbeat_check_fixtures import _iso, _load_heartbeat_check, _write_events_db
from _script_loader import load_script_module

_SCRIPTS_DIR = Path(__file__).parent.parent / "scripts"
_HEARTBEAT_CHECK = _SCRIPTS_DIR / "heartbeat_check.py"
_EVENT_ALARMS = _SCRIPTS_DIR / "heartbeat_event_alarms.py"

_EXTRACTION_CHECK_NAMES = (
    "check_error_events",
    "check_warning_events",
    "check_infra_blocked_events",
    "check_draft_pr_blocked_events",
    "check_ci_headroom_unavailable",
)

_CHECK_NAMES = _EXTRACTION_CHECK_NAMES + (
    "check_local_lane_kill_switch_stalled",
    "check_mergequeue_stalled",
)


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


@pytest.fixture(scope="module")
def alarms() -> ModuleType:
    return load_script_module(_EVENT_ALARMS, "heartbeat_event_alarms")


def test_sibling_module_loads_standalone_and_defines_all_five_checks(
    alarms: ModuleType,
) -> None:
    for name in _EXTRACTION_CHECK_NAMES:
        assert callable(getattr(alarms, name, None)), (
            f"heartbeat_event_alarms.py no longer defines {name} -- "
            "heartbeat_check.py's re-export of it would AttributeError at import"
        )
    assert not hasattr(alarms, "parse_iso"), "dead parse_iso copy reintroduced; use the leaf"
    assert isinstance(alarms.EXPECTED_OPERATIONAL_KINDS, frozenset)


def test_heartbeat_check_reexports_are_the_sibling_objects(hb: ModuleType) -> None:
    sibling = hb._event_alarms
    for name in _CHECK_NAMES:
        reexported = getattr(hb, name)
        assert reexported is getattr(sibling, name), (
            f"hb.{name} is not the heartbeat_event_alarms object -- a local "
            "definition is shadowing the re-export"
        )
        assert Path(reexported.__code__.co_filename).name == "heartbeat_event_alarms.py"
    assert hb.EXPECTED_OPERATIONAL_KINDS is sibling.EXPECTED_OPERATIONAL_KINDS


def test_heartbeat_check_has_no_local_check_defs_to_shadow_the_reexports() -> None:
    tree = parsed(_HEARTBEAT_CHECK)
    local_defs = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    shadowing = sorted(local_defs & set(_CHECK_NAMES))
    assert not shadowing, (
        f"heartbeat_check.py re-declares {shadowing} at module scope -- it "
        "shadows the sibling re-export (and would do so only where the "
        "assignment order lets it). The checks live in "
        "heartbeat_event_alarms.py now; fix them there."
    )


def test_parse_iso_is_byte_identical_to_heartbeat_checks(hb: ModuleType) -> None:
    assert inspect.getsource(leaf.parse_iso) == inspect.getsource(hb.parse_iso), (
        "heartbeat_check.parse_iso drifted from charlie_work.heartbeat_alarms.parse_iso "
        "-- the leaf is the single source; the remaining copy must stay byte-identical"
    )


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(None, id="none"),
        pytest.param("", id="empty-string"),
        pytest.param("not-a-timestamp", id="unparseable"),
        pytest.param("2026-13-45T99:99:99Z", id="invalid-fields"),
        pytest.param(
            datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"), id="now-utc-z"
        ),
        pytest.param(datetime.now(timezone.utc).isoformat(), id="now-utc-offset"),
        pytest.param(datetime.now().isoformat(), id="now-naive"),
    ],
)
def test_parse_iso_copies_agree_on_inputs(hb: ModuleType, value: Any) -> None:
    assert leaf.parse_iso(value) == hb.parse_iso(value)


def test_sibling_never_imports_heartbeat_check() -> None:
    tree = parsed(_EVENT_ALARMS)
    type_checking_only: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        ):
            type_checking_only.update(id(child) for child in ast.walk(node))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if id(node) in type_checking_only:
            continue
        if isinstance(node, ast.Import):
            offenders.extend(a.name for a in node.names if a.name == "heartbeat_check")
        elif isinstance(node, ast.ImportFrom) and node.module == "heartbeat_check":
            offenders.append(f"from {node.module} import ...")
    assert not offenders, (
        f"heartbeat_event_alarms.py imports heartbeat_check {offenders} -- a "
        "back-import cycles through heartbeat_check's own loader block. "
        "Mirror the primitive instead, or take it from the leaf."
    )


def test_sibling_event_kinds_import_stays_guarded() -> None:
    tree = parsed(_EVENT_ALARMS)

    def _imports_event_kinds(node: ast.AST) -> bool:
        return isinstance(node, ast.ImportFrom) and node.module == "charlie_work.event_kinds"

    assert any(_imports_event_kinds(n) for n in ast.walk(tree)), (
        "heartbeat_event_alarms.py no longer imports charlie_work.event_kinds -- "
        "EXPECTED_OPERATIONAL_KINDS must come from that leaf, never be "
        "re-declared locally"
    )
    for try_node in (n for n in ast.walk(tree) if isinstance(n, ast.Try)):
        if any(_imports_event_kinds(n) for child in try_node.body for n in ast.walk(child)):
            handles_import_error = any(
                (h.type is None)
                or (isinstance(h.type, ast.Name) and h.type.id in {"ImportError", "Exception"})
                or (
                    isinstance(h.type, ast.Tuple)
                    and any(
                        isinstance(e, ast.Name) and e.id in {"ImportError", "Exception"}
                        for e in h.type.elts
                    )
                )
                for h in try_node.handlers
            )
            assert handles_import_error, (
                "the charlie_work.event_kinds import's try does not catch "
                "ImportError -- a charlie_work-less venv would crash "
                "heartbeat_check at module load"
            )
            return
    raise AssertionError(
        "the charlie_work.event_kinds import in heartbeat_event_alarms.py is "
        "not inside a try block -- the ImportError degradation guard was lost"
    )


class _RecordingReport:
    def __init__(self) -> None:
        self.anomaly = False
        self.lines: list[str] = []

    def anom(self, check: str, detail: str) -> None:
        self.anomaly = True
        self.lines.append(f"ANOMALY {check}: {detail}")

    def warn(self, check: str, detail: str) -> None:
        self.lines.append(f"WARN {check}: {detail}")

    def ok(self, check: str, facts: str) -> None:
        self.lines.append(f"OK {check}: {facts}")


def _make_duck_repo(tmp_path: Path) -> Any:
    return SimpleNamespace(slug="owner/repo", state_dir=tmp_path / "state")


def _insert_event(state_dir: Path, ts: str, kind: str, level: str, payload: str) -> None:
    conn = sqlite3.connect(str(state_dir / "events.db"))
    try:
        conn.execute(
            "INSERT INTO events (ts, kind, payload, level) VALUES (?, ?, ?, ?)",
            (ts, kind, payload, level),
        )
        conn.commit()
    finally:
        conn.close()


def test_check_error_events_runs_on_duck_typed_report(alarms: ModuleType, tmp_path: Path) -> None:
    repo = _make_duck_repo(tmp_path)
    _write_events_db(repo.state_dir, [(_iso(2), "self_deploy_alarm", "error")])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = _RecordingReport()
    alarms.check_error_events(report, repo, baseline)
    assert report.anomaly
    assert "self_deploy_alarm" in report.lines[-1]


def test_check_ci_headroom_unavailable_warns_and_buckets_payload_reasons(
    alarms: ModuleType, tmp_path: Path
) -> None:
    repo = _make_duck_repo(tmp_path)
    _write_events_db(repo.state_dir, [(_iso(60), "ci_headroom_unavailable", "warning")])
    _insert_event(
        repo.state_dir,
        _iso(1),
        "ci_headroom_unavailable",
        "warning",
        '{"reason": "stale_reading"}',
    )
    _insert_event(
        repo.state_dir,
        _iso(1),
        "ci_headroom_unavailable",
        "warning",
        '{"reason": "stale_reading"}',
    )
    _insert_event(repo.state_dir, _iso(1), "ci_headroom_unavailable", "warning", "not-json")
    _insert_event(repo.state_dir, "not-a-timestamp", "ci_headroom_unavailable", "warning", "{}")
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = _RecordingReport()
    alarms.check_ci_headroom_unavailable(report, repo, baseline)
    assert not report.anomaly, report.lines
    line = report.lines[-1]
    assert line.startswith("WARN ")
    assert "ci_headroom_unavailable since last beat: 4 event(s)" in line
    assert "'stale_reading': 2" in line
    assert "'unknown': 2" in line
    assert "unavailable_rows=5" in line


def test_check_ci_headroom_unavailable_ok_when_no_new_rows(
    alarms: ModuleType, tmp_path: Path
) -> None:
    repo = _make_duck_repo(tmp_path)
    _write_events_db(
        repo.state_dir,
        [
            (_iso(60), "ci_headroom_unavailable", "warning"),
            (_iso(1), "dispatch_started", "info"),
        ],
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = _RecordingReport()
    alarms.check_ci_headroom_unavailable(report, repo, baseline)
    assert not report.anomaly, report.lines
    assert report.lines[-1].startswith("OK ")
    assert "unavailable_rows=1" in report.lines[-1]
    assert "new_since_last_beat=0" in report.lines[-1]


def test_check_ci_headroom_unavailable_anomaly_when_db_missing(
    alarms: ModuleType, tmp_path: Path
) -> None:
    repo = _make_duck_repo(tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = _RecordingReport()
    alarms.check_ci_headroom_unavailable(report, repo, baseline)
    assert report.anomaly
    assert "no events.db" in report.lines[-1]


def test_local_lane_kill_switch_stalled_anomaly_on_seeded_row(
    alarms: ModuleType, tmp_path: Path
) -> None:
    repo = _make_duck_repo(tmp_path)
    _write_events_db(repo.state_dir, [])
    _insert_event(
        repo.state_dir,
        _iso(1),
        "local_lane_kill_switch_stalled",
        "warning",
        '{"switch": "review_dispatch.enabled", "issue_numbers": [5, 9], '
        '"oldest_age_hours": 30.5, "threshold_hours": 12.0}',
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = _RecordingReport()
    alarms.check_local_lane_kill_switch_stalled(report, repo, baseline)
    assert report.anomaly
    line = report.lines[-1]
    assert line.startswith("ANOMALY local_lane_kill_switch_stalled")
    assert "review_dispatch.enabled" in line
    assert "5" in line and "9" in line
    assert "new_since_last_beat=1" in line


def test_local_lane_kill_switch_stalled_ok_when_no_new_rows(
    alarms: ModuleType, tmp_path: Path
) -> None:
    repo = _make_duck_repo(tmp_path)
    _write_events_db(
        repo.state_dir,
        [
            (_iso(60), "local_lane_kill_switch_stalled", "warning"),
            (_iso(1), "dispatch_started", "info"),
        ],
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = _RecordingReport()
    alarms.check_local_lane_kill_switch_stalled(report, repo, baseline)
    assert not report.anomaly, report.lines
    line = report.lines[-1]
    assert line.startswith("OK ")
    assert "stalled_rows=1" in line
    assert "new_since_last_beat=0" in line


def test_local_lane_kill_switch_stalled_anomaly_when_db_missing(
    alarms: ModuleType, tmp_path: Path
) -> None:
    repo = _make_duck_repo(tmp_path)
    repo.state_dir.mkdir(parents=True, exist_ok=True)
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = _RecordingReport()
    alarms.check_local_lane_kill_switch_stalled(report, repo, baseline)
    assert report.anomaly
    assert "no events.db" in report.lines[-1]


def test_local_lane_kill_switch_stalled_counts_unparseable_ts_as_new(
    alarms: ModuleType, tmp_path: Path
) -> None:
    repo = _make_duck_repo(tmp_path)
    _write_events_db(repo.state_dir, [])
    _insert_event(
        repo.state_dir,
        "not-a-timestamp",
        "local_lane_kill_switch_stalled",
        "warning",
        "not-json",
    )
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)
    report = _RecordingReport()
    alarms.check_local_lane_kill_switch_stalled(report, repo, baseline)
    assert report.anomaly
    assert "1 event(s) since last beat" in report.lines[-1]


def test_mergequeue_stalled_warns_on_seeded_row_and_is_ok_otherwise(
    alarms: ModuleType, tmp_path: Path
) -> None:
    repo = _make_duck_repo(tmp_path)
    _write_events_db(repo.state_dir, [])
    baseline = datetime.now(timezone.utc) - timedelta(minutes=10)

    quiet = _RecordingReport()
    alarms.check_mergequeue_stalled(quiet, repo, baseline)
    assert quiet.lines[-1].startswith("OK mergequeue_stalled")

    _insert_event(
        repo.state_dir,
        _iso(1),
        "mergequeue_stalled",
        "warning",
        '{"pr_number": 169, "dwell_hours": 2.01, "threshold_hours": 2.0}',
    )
    report = _RecordingReport()
    alarms.check_mergequeue_stalled(report, repo, baseline)
    assert report.lines[-1].startswith("WARN mergequeue_stalled")
    assert "169" in report.lines[-1]
