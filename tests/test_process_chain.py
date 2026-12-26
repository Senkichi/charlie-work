from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from charlie_work import process_chain as pc


def test_ancestor_chain_returns_ordered_full_chain() -> None:
    rows = {
        300: pc.ProcRow(200, created=5_000.0),
        200: pc.ProcRow(100, created=3_000.0),
        100: pc.ProcRow(1, created=1_000.0),
    }

    assert pc.ancestor_chain_pids(300, rows) == (300, 200, 100, 1)


def test_ancestor_chain_rejects_parent_created_after_child() -> None:
    rows = {
        300: pc.ProcRow(200, created=5_000.0),
        200: pc.ProcRow(100, created=9_000.0),
        100: pc.ProcRow(1, created=1_000.0),
    }

    assert pc.ancestor_chain_pids(300, rows) == (300,)


def test_ancestor_chain_keeps_links_when_stamps_unknown() -> None:
    rows = {300: pc.ProcRow(200), 200: pc.ProcRow(100), 100: pc.ProcRow(1)}

    assert pc.ancestor_chain_pids(300, rows) == (300, 200, 100, 1)


def test_ancestor_chain_ends_at_absent_parent_row() -> None:
    rows = {300: pc.ProcRow(999)}

    assert pc.ancestor_chain_pids(300, rows) == (300, 999)


def test_ancestor_chain_terminates_on_cycle() -> None:
    rows = {5: pc.ProcRow(7), 7: pc.ProcRow(5)}

    assert pc.ancestor_chain_pids(5, rows) == (5, 7)


def test_ancestor_chain_ignores_nonpositive_parent() -> None:
    rows = {4: pc.ProcRow(0)}

    assert pc.ancestor_chain_pids(4, rows) == (4,)


def test_ancestor_chain_honors_hop_cap() -> None:
    rows = {pid: pc.ProcRow(pid - 1) for pid in range(10, 4, -1)}

    assert pc.ancestor_chain_pids(10, rows, max_hops=2) == (10, 9, 8)


def test_proc_rows_reduces_process_infos() -> None:
    infos = [
        SimpleNamespace(pid=10, ppid=5, created=100.0),
        SimpleNamespace(pid=20, ppid=10, created=None),
    ]

    assert pc.proc_rows(infos) == {10: pc.ProcRow(5, 100.0), 20: pc.ProcRow(10, None)}


class _FakePsutilProc:
    def __init__(self, **info: Any) -> None:
        self.info = info


def test_win32_snapshot_normalizes_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pc, "_bulk_ppid_map", lambda: {7: 3, 8: 7})
    monkeypatch.setattr(
        pc,
        "_bulk_create_time_map",
        lambda: {7: 99.5, 8: None, 4: 1.0},
    )

    assert pc.win32_process_ppid_snapshot() == {
        7: pc.ProcRow(3, 99.5),
        8: pc.ProcRow(7, None),
        4: pc.ProcRow(0, 1.0),
    }


def test_win32_snapshot_never_reads_ppid_per_row(monkeypatch: pytest.MonkeyPatch) -> None:
    requested: list[Any] = []
    monkeypatch.setattr(pc, "_bulk_ppid_map", lambda: {7: 3})
    monkeypatch.setattr(pc, "_bulk_create_time_map", lambda: None)
    monkeypatch.setattr(
        pc.psutil,
        "process_iter",
        lambda attrs=None: (
            requested.append(attrs) or iter([_FakePsutilProc(pid=7, create_time=1.0)])
        ),
    )

    assert pc.win32_process_ppid_snapshot() == {7: pc.ProcRow(3, 1.0)}
    assert requested and all("ppid" not in (attrs or []) for attrs in requested)


def test_win32_snapshot_never_enumerates_via_process_iter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pc, "_bulk_ppid_map", lambda: {7: 3})
    monkeypatch.setattr(pc, "_bulk_create_time_map", lambda: {7: 1.0})

    def boom(attrs: Any = None) -> Any:
        raise AssertionError("process_iter must not run while the bulk map exists")

    monkeypatch.setattr(pc.psutil, "process_iter", boom)

    assert pc.win32_process_ppid_snapshot() == {7: pc.ProcRow(3, 1.0)}


def test_win32_snapshot_falls_back_to_process_iter_without_bulk_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pc, "_bulk_ppid_map", lambda: {7: 3, 8: 7})
    monkeypatch.setattr(pc, "_bulk_create_time_map", lambda: None)
    monkeypatch.setattr(
        pc.psutil,
        "process_iter",
        lambda attrs=None: iter(
            [
                _FakePsutilProc(pid=7, create_time=99.5),
                _FakePsutilProc(pid=8, create_time=None),
            ]
        ),
    )

    assert pc.win32_process_ppid_snapshot() == {
        7: pc.ProcRow(3, 99.5),
        8: pc.ProcRow(7, None),
    }


def test_win32_snapshot_failure_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(attrs: Any = None) -> Any:
        raise pc.psutil.Error("substrate broken")

    monkeypatch.setattr(pc, "_bulk_ppid_map", lambda: {})
    monkeypatch.setattr(pc, "_bulk_create_time_map", boom)

    assert pc.win32_process_ppid_snapshot() == {}


def test_bulk_ppid_map_with_platform_ppid_map(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_platform = SimpleNamespace(ppid_map=lambda: {"100": "50", 200: 100, 300: 0})
    monkeypatch.setattr(pc.psutil, "_psplatform", fake_platform, raising=False)

    def boom(attrs: Any = None) -> Any:
        raise AssertionError("process_iter must not be called when ppid_map is present")

    monkeypatch.setattr(pc.psutil, "process_iter", boom)

    assert pc._bulk_ppid_map() == {100: 50, 200: 100, 300: 0}


def test_bulk_ppid_map_fallback_when_platform_ppid_map_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pc.psutil, "_psplatform", None, raising=False)
    monkeypatch.setattr(
        pc.psutil,
        "process_iter",
        lambda attrs=None: iter(
            [
                _FakePsutilProc(pid="100", ppid="50"),
                _FakePsutilProc(pid=200, ppid=100),
                _FakePsutilProc(pid=300, ppid=None),
                _FakePsutilProc(pid="invalid", ppid=1),
                _FakePsutilProc(ppid=1),
            ]
        ),
    )

    assert pc._bulk_ppid_map() == {100: 50, 200: 100, 300: 0}


def test_bulk_ppid_map_fallback_when_ppid_map_attribute_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pc.psutil, "_psplatform", SimpleNamespace(), raising=False)
    monkeypatch.setattr(
        pc.psutil,
        "process_iter",
        lambda attrs=None: iter([_FakePsutilProc(pid=100, ppid=50)]),
    )

    assert pc._bulk_ppid_map() == {100: 50}


def test_bulk_create_time_map_uses_proc_times(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_proc_times(pid: int) -> tuple[float, float, float]:
        calls.append(pid)
        if pid == 8:
            raise PermissionError("denied")
        return (0.0, 0.0, {7: 99.5, 4: 1.0}[pid])

    monkeypatch.setattr(
        pc.psutil,
        "_psplatform",
        SimpleNamespace(cext=SimpleNamespace(proc_times=fake_proc_times)),
        raising=False,
    )
    monkeypatch.setattr(pc.psutil, "pids", lambda: [7, 8, 4])

    assert pc._bulk_create_time_map() == {7: 99.5, 8: None, 4: 1.0}
    assert calls == [7, 8, 4]


def test_bulk_create_time_map_drops_pid_gone_mid_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_proc_times(pid: int) -> tuple[float, float, float]:
        if pid == 8:
            raise ProcessLookupError(pid)
        return (0.0, 0.0, 1.0)

    monkeypatch.setattr(
        pc.psutil,
        "_psplatform",
        SimpleNamespace(cext=SimpleNamespace(proc_times=fake_proc_times)),
        raising=False,
    )
    monkeypatch.setattr(pc.psutil, "pids", lambda: [7, 8])

    assert pc._bulk_create_time_map() == {7: 1.0}


def test_bulk_create_time_map_absent_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pc.psutil, "_psplatform", SimpleNamespace(cext=SimpleNamespace()), raising=False
    )

    assert pc._bulk_create_time_map() is None


def test_optional_proc_times_returns_platform_callable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_proc_times(pid: int) -> tuple[float, float, float]:
        return (0.0, 0.0, 1.0)

    monkeypatch.setattr(
        pc.psutil,
        "_psplatform",
        SimpleNamespace(cext=SimpleNamespace(proc_times=fake_proc_times)),
        raising=False,
    )

    assert pc._optional_proc_times() is fake_proc_times


def test_optional_proc_times_absent_without_psplatform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(pc.psutil, "_psplatform", raising=False)

    assert pc._optional_proc_times() is None


def test_optional_proc_times_absent_without_cext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pc.psutil, "_psplatform", SimpleNamespace(), raising=False)

    assert pc._optional_proc_times() is None


def test_optional_proc_times_absent_without_proc_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pc.psutil, "_psplatform", SimpleNamespace(cext=SimpleNamespace()), raising=False
    )

    assert pc._optional_proc_times() is None


@pytest.mark.skipif(os.name != "nt", reason="Windows-only: real psutil snapshot")
def test_win32_snapshot_real_reports_actual_parent() -> None:
    snapshot = pc.win32_process_ppid_snapshot()
    row = snapshot.get(os.getpid())
    assert row is not None, "own pid missing from the real snapshot"
    assert row.ppid == os.getppid()
    assert row.created is not None


class _FakePsutilProcess:
    def __init__(
        self,
        pid: int,
        rows: dict[int, tuple[int, float | None]],
        probes: list[int],
    ) -> None:
        probes.append(pid)
        self._pid = pid
        self._rows = rows

    def ppid(self) -> int:
        if self._pid not in self._rows:
            raise pc.psutil.NoSuchProcess(self._pid)
        return self._rows[self._pid][0]

    def create_time(self) -> float:
        if self._pid not in self._rows:
            raise pc.psutil.NoSuchProcess(self._pid)
        created = self._rows[self._pid][1]
        if created is None:
            raise pc.psutil.AccessDenied(self._pid)
        return created


def _patch_win32_process(
    monkeypatch: pytest.MonkeyPatch,
    rows: dict[int, tuple[int, float | None]],
) -> list[int]:
    probes: list[int] = []
    monkeypatch.setattr(
        pc.psutil,
        "Process",
        lambda pid: _FakePsutilProcess(pid, rows, probes),
    )
    monkeypatch.setattr(
        pc,
        "_optional_bulk_ppid_map",
        lambda: {pid: row[0] for pid, row in rows.items()},
        raising=False,
    )
    monkeypatch.setattr(pc, "_optional_proc_times", lambda: None, raising=False)
    return probes


def test_win32_ancestor_rows_walks_only_the_chain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {300: (200, 5.0), 200: (100, 3.0), 100: (1, 1.0), 50: (1, 0.5)}
    probes = _patch_win32_process(monkeypatch, rows)

    def boom(attrs: Any = None) -> Any:
        raise AssertionError("win32_ancestor_rows must not enumerate all processes")

    monkeypatch.setattr(pc.psutil, "process_iter", boom)

    assert pc.win32_ancestor_rows(300) == {
        300: pc.ProcRow(200, 5.0),
        200: pc.ProcRow(100, 3.0),
        100: pc.ProcRow(1, 1.0),
    }
    assert 50 not in probes


def test_win32_ancestor_rows_keeps_link_when_create_time_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {300: (200, 5.0), 200: (100, None), 100: (1, 1.0)}
    _patch_win32_process(monkeypatch, rows)

    assert pc.win32_ancestor_rows(300) == {
        300: pc.ProcRow(200, 5.0),
        200: pc.ProcRow(100, None),
        100: pc.ProcRow(1, 1.0),
    }


def test_win32_ancestor_rows_returns_empty_when_self_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_win32_process(monkeypatch, rows={})

    assert pc.win32_ancestor_rows(99999) == {}


def test_win32_ancestor_rows_terminates_on_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {5: (7, 1.0), 7: (5, 1.0)}
    probes = _patch_win32_process(monkeypatch, rows)

    assert pc.win32_ancestor_rows(5) == {5: pc.ProcRow(7, 1.0), 7: pc.ProcRow(5, 1.0)}
    assert probes == [5, 7]


def test_win32_ancestor_rows_takes_ppid_table_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {300: (200, 5.0), 200: (100, 3.0), 100: (1, 1.0)}
    _patch_win32_process(monkeypatch, rows)

    map_calls: list[int] = []

    def spy_map() -> dict[int, int]:
        map_calls.append(1)
        return {pid: row[0] for pid, row in rows.items()}

    monkeypatch.setattr(pc, "_optional_bulk_ppid_map", spy_map)

    ppid_calls: list[int] = []
    real_ppid = _FakePsutilProcess.ppid

    def spy_ppid(self: _FakePsutilProcess) -> int:
        ppid_calls.append(self._pid)
        return real_ppid(self)

    monkeypatch.setattr(_FakePsutilProcess, "ppid", spy_ppid)

    assert pc.win32_ancestor_rows(300) == {
        300: pc.ProcRow(200, 5.0),
        200: pc.ProcRow(100, 3.0),
        100: pc.ProcRow(1, 1.0),
    }
    assert map_calls == [1]
    assert ppid_calls == [1]


def test_win32_ancestor_rows_falls_back_when_no_bulk_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {300: (200, 5.0), 200: (100, 3.0)}
    _patch_win32_process(monkeypatch, rows)
    monkeypatch.setattr(pc, "_optional_bulk_ppid_map", lambda: None)

    assert pc.win32_ancestor_rows(300) == {
        300: pc.ProcRow(200, 5.0),
        200: pc.ProcRow(100, 3.0),
    }


def test_win32_ancestor_rows_reads_stamps_via_proc_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {300: (200, 5.0), 200: (100, 3.0), 100: (1, 1.0)}
    _patch_win32_process(monkeypatch, rows)

    stamps = {300: 5.0, 200: 3.0, 100: 1.0}
    proc_times_calls: list[int] = []

    def fake_proc_times(pid: int) -> tuple[float, float, float]:
        proc_times_calls.append(pid)
        return (0.0, 0.0, stamps[pid])

    monkeypatch.setattr(pc, "_optional_proc_times", lambda: fake_proc_times)

    def forbidden_create_time(self: _FakePsutilProcess) -> float:
        raise AssertionError(
            "win32_ancestor_rows must not call Process.create_time() when "
            "cext.proc_times is available -- its proc_info fallback is the "
            "per-denied-ancestor cost this leg exists to avoid"
        )

    monkeypatch.setattr(_FakePsutilProcess, "create_time", forbidden_create_time)

    assert pc.win32_ancestor_rows(300) == {
        300: pc.ProcRow(200, 5.0),
        200: pc.ProcRow(100, 3.0),
        100: pc.ProcRow(1, 1.0),
    }
    assert proc_times_calls == [300, 200, 100]


def test_win32_ancestor_rows_proc_times_denied_keeps_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {300: (200, 5.0), 200: (100, 3.0), 100: (1, 1.0)}
    _patch_win32_process(monkeypatch, rows)

    def fake_proc_times(pid: int) -> tuple[float, float, float]:
        if pid == 200:
            raise PermissionError("Access is denied")
        return (0.0, 0.0, rows[pid][1])

    monkeypatch.setattr(pc, "_optional_proc_times", lambda: fake_proc_times)

    assert pc.win32_ancestor_rows(300) == {
        300: pc.ProcRow(200, 5.0),
        200: pc.ProcRow(100, None),
        100: pc.ProcRow(1, 1.0),
    }


def test_win32_ancestor_rows_real_chain_contains_self_and_parent() -> None:
    rows = pc.win32_ancestor_rows(os.getpid())

    assert os.getpid() in rows
    assert rows[os.getpid()].ppid == os.getppid()
    assert os.getppid() in rows
    assert all(row.created is None or isinstance(row.created, float) for row in rows.values())


def test_posix_snapshot_reads_fabricated_procfs(tmp_path: Path) -> None:
    for pid, ppid in {100: 50, 200: 100}.items():
        proc_dir = tmp_path / str(pid)
        proc_dir.mkdir()
        (proc_dir / "stat").write_text(f"{pid} (weird (name)) S {ppid} 1 2 3", encoding="utf-8")
    (tmp_path / "notapid").mkdir()

    assert pc.posix_process_ppid_snapshot(tmp_path) == {
        100: pc.ProcRow(50),
        200: pc.ProcRow(100),
    }
