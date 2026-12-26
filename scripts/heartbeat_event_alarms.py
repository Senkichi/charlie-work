from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from datetime import datetime

    from heartbeat_check import RepoInfo, Report

try:
    from charlie_work.event_kinds import EXPECTED_OPERATIONAL_KINDS
except ImportError:
    EXPECTED_OPERATIONAL_KINDS: frozenset[str] = frozenset()

_LEAF_DIR = Path(__file__).resolve().parent.parent / "src" / "charlie_work"
_HA_LEAF_NAME = "_cw_heartbeat_alarms"


def _load_leaf_by_path(module_name: str, filename: str) -> Any:
    import importlib.util
    import sys

    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    path = _LEAF_DIR / filename
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    except Exception:  # noqa: BLE001 - absent/corrupt leaf => caller reports ANOMALY
        sys.modules.pop(module_name, None)
        return None


def load_alarm_leaves() -> tuple[Any, Any]:
    try:
        from charlie_work import heartbeat_alarms as ha
    except ImportError:
        ha = _load_leaf_by_path(_HA_LEAF_NAME, "heartbeat_alarms.py")
    try:
        from charlie_work import heartbeat_alarms_fleet as haf
    except ImportError:
        haf = _load_leaf_by_path("_cw_heartbeat_alarms_fleet", "heartbeat_alarms_fleet.py")
    return ha, haf


def load_foreman_alarm_leaf() -> Any:
    try:
        from charlie_work import heartbeat_alarms_foreman as haff
    except ImportError:
        haff = _load_leaf_by_path("_cw_heartbeat_alarms_foreman", "heartbeat_alarms_foreman.py")
    return haff


_ha, _ = load_alarm_leaves()


def _read_rows(
    report: Report, check: str, db_path: Path, prefix: str, queries: list[tuple[str, tuple]]
) -> list[list[tuple]] | None:
    if not db_path.exists():
        report.anom(check, f"{prefix}: no events.db at {db_path}")
        return None
    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error as exc:
        report.anom(check, f"{prefix}: events.db unreadable: {exc}")
        return None
    try:
        try:
            table_row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone()
            if table_row is None:
                report.anom(check, f"{prefix}: events.db has no events table")
                return None
            return [conn.execute(sql, params).fetchall() for sql, params in queries]
        except sqlite3.Error as exc:
            report.anom(check, f"{prefix}: events.db unreadable: {exc}")
            return None
    finally:
        conn.close()


def _run(
    report: Report,
    repo: RepoInfo,
    base: str,
    prefix: str,
    queries: list[tuple[str, tuple]],
    evaluate: Callable[..., Any],
) -> None:
    check = f"{base} {repo.slug}"
    if _ha is None:
        report.anom(check, "cannot evaluate: charlie_work.heartbeat_alarms not importable")
        return
    results = _read_rows(report, check, repo.state_dir / "events.db", prefix, queries)
    if results is None:
        return
    out = evaluate(*results)
    for finding in out if isinstance(out, list) else [out]:
        _ha.emit(report, finding)


def check_error_events(report: Report, repo: RepoInfo, baseline: datetime) -> None:
    _run(
        report,
        repo,
        "error-events",
        "cannot check for alarms",
        [("SELECT ts, kind FROM events WHERE level = 'error'", ())],
        lambda rows: _ha.eval_error_events(repo.slug, rows, baseline),
    )


def check_warning_events(report: Report, repo: RepoInfo, baseline: datetime) -> None:
    _run(
        report,
        repo,
        "warning-events",
        "cannot check for warnings",
        [("SELECT ts, kind FROM events WHERE level = 'warning'", ())],
        lambda rows: _ha.eval_warning_events(
            repo.slug, rows, baseline, EXPECTED_OPERATIONAL_KINDS
        ),
    )


def check_infra_blocked_events(report: Report, repo: RepoInfo, baseline: datetime) -> None:
    _run(
        report,
        repo,
        "infra-blocked-events",
        "cannot check",
        [
            ("SELECT ts, kind FROM events WHERE kind = ?", ("check_infra_blocked",)),
            ("SELECT ts FROM events WHERE kind = ?", ("infra_blocked_escalated",)),
        ],
        lambda blocked, escalated: _ha.eval_infra_blocked(repo.slug, blocked, escalated, baseline),
    )


def check_draft_pr_blocked_events(report: Report, repo: RepoInfo, baseline: datetime) -> None:
    _run(
        report,
        repo,
        "draft-pr-blocked-events",
        "cannot check",
        [("SELECT ts FROM events WHERE kind = ?", ("draft_pr_blocked",))],
        lambda rows: _ha.eval_draft_pr_blocked(repo.slug, rows, baseline),
    )


def check_ci_headroom_unavailable(report: Report, repo: RepoInfo, baseline: datetime) -> None:
    _run(
        report,
        repo,
        "ci-headroom-unavailable-events",
        "cannot check",
        [("SELECT ts, payload FROM events WHERE kind = ?", ("ci_headroom_unavailable",))],
        lambda rows: _ha.eval_ci_headroom_unavailable(repo.slug, rows, baseline),
    )


LOCAL_LANE_KILL_SWITCH_STALLED = "local_lane_kill_switch_stalled"

MERGEQUEUE_STALLED = "mergequeue_stalled"


def check_local_lane_kill_switch_stalled(
    report: Report, repo: RepoInfo, baseline: datetime
) -> None:
    _run(
        report,
        repo,
        "local_lane_kill_switch_stalled",
        "cannot check",
        [("SELECT ts, payload FROM events WHERE kind = ?", (LOCAL_LANE_KILL_SWITCH_STALLED,))],
        lambda rows: _ha.eval_local_lane_stalled(repo.slug, rows, baseline),
    )


def check_mergequeue_stalled(report: Report, repo: RepoInfo, baseline: datetime) -> None:
    _run(
        report,
        repo,
        "mergequeue_stalled",
        "cannot check",
        [("SELECT ts, payload FROM events WHERE kind = ?", (MERGEQUEUE_STALLED,))],
        lambda rows: _ha.eval_mergequeue_stalled(repo.slug, rows, baseline),
    )
