from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from _supervise_fixtures import _make_fake_runner
from charlie_work import layout
from charlie_work.instrumentation import query_events
from charlie_work.pending_sync import (
    BootSyncRepair,
    heal_pending_sync_at_boot,
)
from charlie_work.subprocess_runner import RunResult, run_captured


def _plant_marker(state_root: Path, *, from_sha: str = "abc123", to_sha: str = "def456") -> Path:
    marker_path = layout.pending_sync_path(state_root)
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(json.dumps({"from_sha": from_sha, "to_sha": to_sha}), encoding="utf-8")
    return marker_path


def _state_root(tmp_path: Path) -> Path:
    return layout.default_state_root(tmp_path)


def _heal(
    tmp_path: Path,
    *,
    live_count: int = 0,
    run_command: Any,
) -> BootSyncRepair:
    return heal_pending_sync_at_boot(
        tmp_path,
        state_root=_state_root(tmp_path),
        live_count=lambda: live_count,
        run_command=run_command,
    )


def test_boot_repair_syncs_and_clears_marker_at_head(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    marker_path = _plant_marker(state_root)
    state_path = layout.state_file_path(state_root)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome == BootSyncRepair(
        detected_via="marker", synced=True, deferred=False, detail=None
    )
    assert [c[0] for c in calls] == [
        ["git", "rev-parse", "HEAD"],
        ["uv", "sync", "--locked", "--inexact"],
    ]
    assert not marker_path.exists()

    events = query_events(state_path, kind="self_deploy_boot_sync")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["detected_via"] == "marker"
    assert payload["synced"] is True
    assert payload["deferred"] is False
    assert payload["cleared_marker"] is True
    assert payload["post_sync_check"] == "skipped"


def test_boot_repair_defers_to_live_workers(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    marker_path = _plant_marker(state_root)
    state_path = layout.state_file_path(state_root)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
        ]
    )

    outcome = _heal(tmp_path, live_count=2, run_command=runner)

    assert outcome.deferred is True
    assert outcome.synced is False
    assert outcome.detected_via == "marker"
    assert [c[0] for c in calls] == [["git", "rev-parse", "HEAD"]]
    assert marker_path.exists()

    events = query_events(state_path, kind="self_deploy_boot_sync")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["deferred"] is True
    assert payload["live_count"] == 2
    assert payload["synced"] is False


def test_boot_repair_ignores_marker_not_at_head_when_env_consistent(
    tmp_path: Path,
) -> None:
    state_root = _state_root(tmp_path)
    marker_path = _plant_marker(state_root, to_sha="zzz999")
    (tmp_path / "uv.lock").write_bytes(b"lock\n")
    state_path = layout.state_file_path(state_root)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome.detected_via is None
    assert outcome.synced is False
    assert [c[0] for c in calls] == [
        ["git", "rev-parse", "HEAD"],
        ["uv", "sync", "--locked", "--check", "--inexact"],
    ]
    assert marker_path.exists()
    assert query_events(state_path, kind="self_deploy_boot_sync") == []


def test_boot_repair_probe_detects_skew_without_marker(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    (tmp_path / "uv.lock").write_bytes(b"lock\n")
    state_path = layout.state_file_path(state_root)

    runner, calls = _make_fake_runner(
        [
            RunResult(1, "", "environment is not in sync"),
            RunResult(0, "", ""),
            RunResult(0, "", ""),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome == BootSyncRepair(
        detected_via="probe", synced=True, deferred=False, detail=None
    )
    assert [c[0] for c in calls] == [
        ["uv", "sync", "--locked", "--check", "--inexact"],
        ["uv", "sync", "--locked", "--inexact"],
        ["uv", "sync", "--locked", "--check", "--inexact"],
    ]
    events = query_events(state_path, kind="self_deploy_boot_sync")
    assert len(events) == 1
    assert events[0]["payload"]["detected_via"] == "probe"
    assert events[0]["payload"]["cleared_marker"] is False
    assert events[0]["payload"]["post_sync_check"] == "clean"


def test_boot_repair_sync_that_leaves_drift_reports_not_synced(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    (tmp_path / "uv.lock").write_bytes(b"lock\n")
    state_path = layout.state_file_path(state_root)

    runner, calls = _make_fake_runner(
        [
            RunResult(1, "", "environment is not in sync"),
            RunResult(0, "", ""),
            RunResult(1, "", "environment is not in sync"),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome.synced is False
    assert outcome.deferred is False
    assert outcome.detected_via == "probe"
    assert outcome.detail is not None
    assert "did not converge" in outcome.detail
    assert [c[0] for c in calls] == [
        ["uv", "sync", "--locked", "--check", "--inexact"],
        ["uv", "sync", "--locked", "--inexact"],
        ["uv", "sync", "--locked", "--check", "--inexact"],
    ]
    events = query_events(state_path, kind="self_deploy_boot_sync")
    assert len(events) == 1
    payload = events[0]["payload"]
    assert payload["synced"] is False
    assert payload["post_sync_check"] == "drift"
    assert "did not converge" in payload["error"]


def test_boot_repair_marker_sync_that_leaves_drift_clears_marker_without_synced(
    tmp_path: Path,
) -> None:
    state_root = _state_root(tmp_path)
    marker_path = _plant_marker(state_root)
    (tmp_path / "uv.lock").write_bytes(b"lock\n")

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
            RunResult(1, "", "environment is not in sync"),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome.synced is False
    assert outcome.detected_via == "marker"
    assert outcome.detail is not None
    assert "did not converge" in outcome.detail
    assert [c[0] for c in calls] == [
        ["git", "rev-parse", "HEAD"],
        ["uv", "sync", "--locked", "--inexact"],
        ["uv", "sync", "--locked", "--check", "--inexact"],
    ]
    assert not marker_path.exists()
    (event,) = query_events(layout.state_file_path(state_root), kind="self_deploy_boot_sync")
    assert event["payload"]["cleared_marker"] is True
    assert event["payload"]["synced"] is False


@pytest.mark.parametrize(
    "post_probe",
    [
        pytest.param(
            RunResult(2, "", "error: Failed to parse `uv.lock`", error="command exited 2"),
            id="uv-error",
        ),
        pytest.param(
            RunResult(None, "", "", timed_out=True, error="command timed out after 30s"),
            id="timeout",
        ),
    ],
)
def test_boot_repair_inconclusive_post_sync_probe_stays_synced(
    tmp_path: Path, post_probe: RunResult
) -> None:
    state_root = _state_root(tmp_path)
    (tmp_path / "uv.lock").write_bytes(b"lock\n")

    runner, _calls = _make_fake_runner(
        [
            RunResult(1, "", "environment is not in sync"),
            RunResult(0, "", ""),
            post_probe,
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome == BootSyncRepair(
        detected_via="probe", synced=True, deferred=False, detail=None
    )
    (event,) = query_events(layout.state_file_path(state_root), kind="self_deploy_boot_sync")
    assert event["payload"]["synced"] is True
    assert event["payload"]["post_sync_check"] == "inconclusive"


def test_boot_repair_failed_sync_keeps_marker(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    marker_path = _plant_marker(state_root)
    state_path = layout.state_file_path(state_root)

    runner, _calls = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(1, "", "ResolutionImpossible: no matching version"),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome.synced is False
    assert outcome.detected_via == "marker"
    assert outcome.detail is not None
    assert "ResolutionImpossible" in outcome.detail
    assert marker_path.exists()
    events = query_events(state_path, kind="self_deploy_boot_sync")
    assert len(events) == 1
    assert events[0]["payload"]["synced"] is False
    assert "ResolutionImpossible" in events[0]["payload"]["error"]


def test_boot_repair_noop_when_nothing_pending(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    (tmp_path / "uv.lock").write_bytes(b"lock\n")
    state_path = layout.state_file_path(state_root)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "", ""),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome == BootSyncRepair(detected_via=None, synced=False, deferred=False, detail=None)
    assert [c[0] for c in calls] == [["uv", "sync", "--locked", "--check", "--inexact"]]
    assert query_events(state_path, kind="self_deploy_boot_sync") == []


def test_boot_repair_skips_probe_without_lockfile(tmp_path: Path) -> None:
    runner, calls = _make_fake_runner([])

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome.detected_via is None
    assert calls == []


def test_boot_repair_marker_at_head_syncs_without_lockfile(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    marker_path = _plant_marker(state_root)

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
            RunResult(0, "", ""),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome == BootSyncRepair(
        detected_via="marker", synced=True, deferred=False, detail=None
    )
    assert [c[0] for c in calls] == [
        ["git", "rev-parse", "HEAD"],
        ["uv", "sync", "--locked", "--inexact"],
    ]
    assert not marker_path.exists()


def test_boot_repair_marker_not_at_head_noop_without_lockfile(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    marker_path = _plant_marker(state_root, to_sha="zzz999")

    runner, calls = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome == BootSyncRepair()
    assert [c[0] for c in calls] == [["git", "rev-parse", "HEAD"]]
    assert marker_path.exists()


def test_boot_repair_probe_uv_error_is_not_drift(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    (tmp_path / "uv.lock").write_bytes(b"lock\n")
    state_path = layout.state_file_path(state_root)

    runner, calls = _make_fake_runner(
        [
            RunResult(
                returncode=2,
                stdout="",
                stderr="error: Failed to parse `uv.lock`",
                error="command exited 2",
            ),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome.detected_via is None
    assert outcome.synced is False
    assert outcome.detail is not None
    assert "Failed to parse" in outcome.detail
    assert [c[0] for c in calls] == [["uv", "sync", "--locked", "--check", "--inexact"]]
    events = query_events(state_path, kind="self_deploy_boot_sync")
    assert len(events) == 1
    assert events[0]["payload"]["synced"] is False
    assert "Failed to parse" in events[0]["payload"]["error"]


def test_boot_repair_probe_timeout_is_not_drift(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    (tmp_path / "uv.lock").write_bytes(b"lock\n")
    state_path = layout.state_file_path(state_root)

    runner, calls = _make_fake_runner(
        [
            RunResult(
                returncode=None,
                stdout="",
                stderr="",
                timed_out=True,
                error="command timed out after 30s",
            ),
        ]
    )

    outcome = _heal(tmp_path, run_command=runner)

    assert outcome.detected_via is None
    assert outcome.synced is False
    assert outcome.detail is not None
    assert "timed out" in outcome.detail
    assert [c[0] for c in calls] == [["uv", "sync", "--locked", "--check", "--inexact"]]
    events = query_events(state_path, kind="self_deploy_boot_sync")
    assert len(events) == 1
    assert "timed out" in events[0]["payload"]["error"]


def test_boot_repair_never_raises(tmp_path: Path) -> None:
    state_root = _state_root(tmp_path)
    _plant_marker(state_root)

    def _exploding_count() -> int:
        raise RuntimeError("fleet registry exploded")

    runner, _calls = _make_fake_runner(
        [
            RunResult(0, "def456\n", ""),
        ]
    )

    outcome = heal_pending_sync_at_boot(
        tmp_path,
        state_root=state_root,
        live_count=_exploding_count,
        run_command=runner,
    )

    assert outcome.synced is False
    assert outcome.detail is not None
    assert "fleet registry exploded" in outcome.detail


def _write_scratch_wheel(wheel_path: Path) -> None:
    import base64
    import hashlib
    import zipfile

    records: list[str] = []

    def add(zf: zipfile.ZipFile, arcname: str, data: bytes) -> None:
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        records.append(f"{arcname},sha256={digest},{len(data)}")
        zf.writestr(arcname, data)

    with zipfile.ZipFile(wheel_path, "w", zipfile.ZIP_DEFLATED) as zf:
        add(zf, "localdep/__init__.py", b'"""local dep"""\n')
        add(
            zf,
            "localdep-0.1.dist-info/METADATA",
            b"Metadata-Version: 2.1\nName: localdep\nVersion: 0.1\n",
        )
        add(
            zf,
            "localdep-0.1.dist-info/WHEEL",
            b"Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        records.append("localdep-0.1.dist-info/RECORD,,")
        zf.writestr("localdep-0.1.dist-info/RECORD", "\n".join(records) + "\n")


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary not available")
def test_boot_repair_real_uv_preserves_installed_extras(tmp_path: Path) -> None:
    scratch = tmp_path / "uvproj"
    (scratch / "vendor").mkdir(parents=True)
    _write_scratch_wheel(scratch / "vendor" / "localdep-0.1-py3-none-any.whl")
    (scratch / "pyproject.toml").write_text(
        "[project]\n"
        'name = "boot-probe-test"\n'
        'version = "0.0.1"\n'
        'requires-python = ">=3.10"\n'
        'dependencies = ["localdep"]\n'
        "\n"
        "[tool.uv.sources]\n"
        'localdep = { path = "vendor/localdep-0.1-py3-none-any.whl" }\n',
        encoding="utf-8",
    )
    state_root = tmp_path / "state"
    state_root.mkdir()

    lock = run_captured(["uv", "lock"], cwd=scratch, timeout_seconds=60)
    if not lock.ok:
        pytest.skip(f"uv lock unavailable in this environment: {lock.stderr or lock.error}")
    sync = run_captured(["uv", "sync", "--locked"], cwd=scratch, timeout_seconds=120)
    if not sync.ok or not (scratch / ".venv").exists():
        pytest.skip(f"uv sync unavailable in this environment: {sync.stderr or sync.error}")

    venv = scratch / ".venv"
    candidates = [venv / "Lib" / "site-packages", *sorted(venv.glob("lib/python*/site-packages"))]
    site_packages = next((p for p in candidates if p.is_dir()), None)
    assert site_packages is not None, f"no site-packages under {venv}"
    assert (site_packages / "localdep-0.1.dist-info").is_dir()

    extra = site_packages / "extraneous_pkg-0.1.dist-info"
    extra.mkdir()
    (extra / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: extraneous-pkg\nVersion: 0.1\n", encoding="utf-8"
    )
    (extra / "WHEEL").write_text(
        "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        encoding="utf-8",
    )
    (extra / "RECORD").write_text("", encoding="utf-8")

    exact_probe = run_captured(
        ["uv", "sync", "--locked", "--check"], cwd=scratch, timeout_seconds=60
    )
    assert exact_probe.returncode == 1, (
        f"exact-mode --check should flag the extraneous package: {exact_probe}"
    )

    outcome = heal_pending_sync_at_boot(
        scratch,
        state_root=state_root,
        live_count=lambda: 0,
        run_command=run_captured,
    )

    assert outcome == BootSyncRepair(detected_via=None, synced=False, deferred=False, detail=None)
    assert extra.is_dir()
    assert query_events(layout.state_file_path(state_root), kind="self_deploy_boot_sync") == []

    shutil.rmtree(site_packages / "localdep-0.1.dist-info")
    shutil.rmtree(site_packages / "localdep")
    outcome = heal_pending_sync_at_boot(
        scratch,
        state_root=state_root,
        live_count=lambda: 0,
        run_command=run_captured,
    )
    assert outcome.detected_via == "probe"
    assert outcome.synced is True
    assert (site_packages / "localdep-0.1.dist-info").is_dir()
    assert extra.is_dir()
