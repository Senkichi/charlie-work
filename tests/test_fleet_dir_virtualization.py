from __future__ import annotations

import logging
import os
import pathlib
from pathlib import Path
from typing import Any, Iterator

import pytest

from charlie_work.fleet_paths import (
    detect_path_virtualization,
    warn_fleet_dir_virtualization_on_write,
)


@pytest.fixture(autouse=True)
def _fresh_fleet_route_cache() -> Iterator[None]:
    from charlie_work import fleet_paths

    fleet_paths._FLEET_PROBE_CACHE.clear()
    fleet_paths._ADMIN_SHARE_WARNED.clear()
    yield
    fleet_paths._FLEET_PROBE_CACHE.clear()
    fleet_paths._ADMIN_SHARE_WARNED.clear()


def _patch_resolve_to_diverge(monkeypatch: Any, literal: Path, redirected: Path) -> None:
    real_resolve = pathlib.Path.resolve

    def fake_resolve(self, *args, **kwargs):
        result = real_resolve(self, *args, **kwargs)
        if os.path.normcase(os.fspath(result)) == os.path.normcase(os.fspath(literal)):
            return redirected
        return result

    monkeypatch.setattr(pathlib.Path, "resolve", fake_resolve)


def test_detect_path_virtualization_returns_none_when_equal(tmp_path: Path) -> None:
    literal = tmp_path / "fleet"
    literal.mkdir(parents=True, exist_ok=True)
    assert detect_path_virtualization(literal) is None


def test_detect_path_virtualization_returns_pair_when_diverged(
    tmp_path: Path, monkeypatch: Any
) -> None:
    literal = tmp_path / "fleet"
    redirected = tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work"
    _patch_resolve_to_diverge(monkeypatch, literal, redirected)

    diverged = detect_path_virtualization(literal)
    assert diverged is not None
    assert diverged[0] == literal
    assert diverged[1] == redirected


def test_detect_path_virtualization_treats_case_only_difference_as_equal(
    tmp_path: Path, monkeypatch: Any
) -> None:
    literal = tmp_path / "fleet"
    literal.mkdir(parents=True, exist_ok=True)
    upper = Path(os.path.normcase(os.fspath(literal)).upper())
    real_resolve = pathlib.Path.resolve

    def fake_resolve(self, *args, **kwargs):
        result = real_resolve(self, *args, **kwargs)
        if os.path.normcase(os.fspath(result)) == os.path.normcase(os.fspath(literal)):
            return upper
        return result

    monkeypatch.setattr(pathlib.Path, "resolve", fake_resolve)

    assert detect_path_virtualization(literal) is None


def test_warn_on_write_logs_when_diverged(tmp_path: Path, monkeypatch: Any, caplog: Any) -> None:
    literal = tmp_path / "fleet"
    redirected = tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work"
    _patch_resolve_to_diverge(monkeypatch, literal, redirected)

    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_paths"):
        warn_fleet_dir_virtualization_on_write(literal, context="writing test-state.json")

    assert any(
        "Fleet dir virtualization" in record.message
        and "writing test-state.json" in record.message
        for record in caplog.records
    )
    joined = " ".join(record.message for record in caplog.records)
    assert str(literal) in joined
    assert str(redirected) in joined
    assert "#624" in joined


def test_warn_on_write_is_silent_when_equal(tmp_path: Path, caplog: Any) -> None:
    literal = tmp_path / "fleet"
    literal.mkdir(parents=True, exist_ok=True)

    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_paths"):
        warn_fleet_dir_virtualization_on_write(literal, context="writing test-state.json")

    assert not any("Fleet dir virtualization" in record.message for record in caplog.records)


def test_warn_on_write_never_raises_on_resolve_error(tmp_path: Path, monkeypatch: Any) -> None:
    literal = tmp_path / "fleet"

    def raising_resolve(self, *args, **kwargs):
        raise OSError("simulated unresolvable path")

    monkeypatch.setattr(pathlib.Path, "resolve", raising_resolve)

    warn_fleet_dir_virtualization_on_write(literal, context="writing test-state.json")


def test_touch_repo_warns_when_fleet_dir_is_virtualized(
    tmp_path: Path, monkeypatch: Any, caplog: Any
) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.paths import runtime_paths

    fleet = tmp_path / "fleet"
    fleet.mkdir(parents=True, exist_ok=True)
    redirected = tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work"
    _patch_resolve_to_diverge(monkeypatch, fleet, redirected)

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)

    class _FakeGH:
        def name_with_owner(self) -> str:
            return "owner/repo"

    paths = runtime_paths(repo_root, ".var/charlie-work")

    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_paths"):
        touch_repo(str(fleet), repo_root, paths, _FakeGH())  # type: ignore[arg-type]

    assert any("fleet.json" in record.message for record in caplog.records)


def test_touch_repo_is_silent_when_not_virtualized(tmp_path: Path, caplog: Any) -> None:
    from charlie_work.fleet_registry import touch_repo
    from charlie_work.paths import runtime_paths

    fleet = tmp_path / "fleet"
    fleet.mkdir(parents=True, exist_ok=True)
    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)

    class _FakeGH:
        def name_with_owner(self) -> str:
            return "owner/repo"

    paths = runtime_paths(repo_root, ".var/charlie-work")

    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_paths"):
        touch_repo(str(fleet), repo_root, paths, _FakeGH())  # type: ignore[arg-type]

    assert not any("Fleet dir virtualization" in record.message for record in caplog.records)


def test_allocation_prologue_warns_when_fleet_dir_is_virtualized(
    tmp_path: Path, monkeypatch: Any, caplog: Any
) -> None:
    import json
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from charlie_work.fleet_dispatch import (
        _CiFleetDirtyCheck,
        _run_fleet_allocation_prologue,
    )

    fleet = tmp_path / "fleet"
    fleet.mkdir(parents=True, exist_ok=True)
    redirected = tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work"
    _patch_resolve_to_diverge(monkeypatch, fleet, redirected)

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)

    (fleet / "fleet.json").write_text(
        json.dumps(
            {"version": 1, "repos": {"owner/repo": {"repo_root": str(repo_root)}}},
            indent=2,
        ),
        encoding="utf-8",
    )

    config = SimpleNamespace(
        runner_allocation=SimpleNamespace(
            enabled=True, max_running_runners=4, managed_root="C:/test-root"
        ),
        supervisor=SimpleNamespace(full_pass_interval_seconds=300),
        runtime=None,
        runner_scaling=SimpleNamespace(managed_root="C:/test-root"),
    )

    result = MagicMock(
        ok=True,
        skipped=True,
        notes=("no configured runners",),
        error=None,
        started=0,
        parked=0,
        results=(),
        plan=None,
    )
    with (
        patch(
            "charlie_work.fleet_dispatch.run_allocation_pass",
            return_value=result,
        ),
        patch("charlie_work.fleet_dispatch.GitHub"),
        patch(
            "charlie_work.fleet_dispatch._ci_fleet_worktree_dirty",
            return_value=_CiFleetDirtyCheck(is_dirty=False),
        ),
        patch(
            "charlie_work.fleet_dispatch.warn_fleet_dir_virtualization_on_write",
            wraps=warn_fleet_dir_virtualization_on_write,
        ) as warn_spy,
    ):
        with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_paths"):
            _run_fleet_allocation_prologue(str(fleet), config, dry_run=False)

    warn_spy.assert_called_once_with(fleet, context="writing fleet allocation events")
    assert any(
        "Fleet dir virtualization" in record.message
        and "writing fleet allocation events" in record.message
        for record in caplog.records
    )


def test_purepath_equality_already_folds_case_per_flavour() -> None:
    from pathlib import PurePosixPath, PureWindowsPath

    assert PureWindowsPath("C:/Foo/Bar") == PureWindowsPath("c:/foo/bar")
    assert PurePosixPath("/Foo/Bar") != PurePosixPath("/foo/bar")
    assert PureWindowsPath("C:/Foo") == PureWindowsPath(r"C:\Foo")


def test_paths_equal_collapses_str_and_path_operands(tmp_path: Path) -> None:
    from charlie_work.fleet_paths import _paths_equal

    assert str(tmp_path) != tmp_path
    assert _paths_equal(str(tmp_path), tmp_path)  # type: ignore[arg-type]
    assert _paths_equal(tmp_path, str(tmp_path))  # type: ignore[arg-type]


def test_paths_equal_still_reports_genuine_divergence(tmp_path: Path) -> None:
    from charlie_work.fleet_paths import _paths_equal

    assert not _paths_equal(tmp_path / "literal", tmp_path / "redirected")


def test_fleet_dir_virtualization_reports_virtualized_fleet_json(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work.fleet_paths import fleet_dir_virtualization

    fleet = tmp_path / "charlie-work"
    fleet.mkdir(parents=True)
    fleet_json = fleet / "fleet.json"
    fleet_json.write_text("{}", encoding="utf-8")
    redirected = (
        tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work" / "fleet.json"
    )
    _patch_resolve_to_diverge(monkeypatch, fleet_json, redirected)

    findings = fleet_dir_virtualization(override=str(fleet))
    assert findings is not None
    assert [pair[0] for pair in findings] == [fleet_json]
    assert [pair[1] for pair in findings] == [redirected]


def test_fleet_dir_virtualization_no_findings_without_diverging_file(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work.fleet_paths import fleet_dir_virtualization

    fleet = tmp_path / "charlie-work"
    fleet.mkdir(parents=True)
    (fleet / "fleet.json").write_text("{}", encoding="utf-8")
    (fleet / "config.yaml").write_text("b: 1", encoding="utf-8")

    assert fleet_dir_virtualization(override=str(fleet)) is None


def test_warn_on_write_reports_virtualized_file_inside_directory(
    tmp_path: Path, monkeypatch: Any, caplog: Any
) -> None:
    fleet = tmp_path / "charlie-work"
    fleet.mkdir(parents=True)
    fleet_json = fleet / "fleet.json"
    fleet_json.write_text("{}", encoding="utf-8")
    redirected = (
        tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work" / "fleet.json"
    )
    _patch_resolve_to_diverge(monkeypatch, fleet_json, redirected)

    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_paths"):
        warn_fleet_dir_virtualization_on_write(fleet, context="writing fleet.json")

    joined = " ".join(record.message for record in caplog.records)
    assert "#2806" in joined
    assert str(fleet_json) in joined
    assert str(redirected) in joined


def test_doctor_virtualization_check_is_error_for_forked_state_file(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import doctor

    fleet = tmp_path / "charlie-work"
    fleet.mkdir(parents=True)
    fleet_json = fleet / "fleet.json"
    fleet_json.write_text("{}", encoding="utf-8")
    redirected = (
        tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work" / "fleet.json"
    )
    _patch_resolve_to_diverge(monkeypatch, fleet_json, redirected)

    checks: list[tuple[str, bool, str, str]] = []

    def add(name: str, ok: bool, detail: str, *, severity: str = "error") -> None:
        checks.append((name, ok, detail, severity))

    doctor._check_fleet_dir_virtualization(add, fleet_dir_override=str(fleet))

    assert [c[0] for c in checks] == ["fleet dir virtualization"]
    assert checks[0][1] is False
    assert checks[0][3] == "error"
    assert "fleet.json" in checks[0][2]
    assert str(redirected) in checks[0][2]


def test_doctor_virtualization_check_stays_warning_for_dir_divergence(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import doctor

    fleet = tmp_path / "fleet"
    fleet.mkdir(parents=True)
    redirected = tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work"
    _patch_resolve_to_diverge(monkeypatch, fleet, redirected)

    checks: list[tuple[str, str]] = []

    def add(name: str, ok: bool, detail: str, *, severity: str = "error") -> None:
        checks.append((name, severity))

    doctor._check_fleet_dir_virtualization(add, fleet_dir_override=str(fleet))

    assert len(checks) == 1
    assert checks[0][1] == "warning"


def _assert_severity(tmp_path: Path, monkeypatch: Any, filename: str, expected: str) -> str:
    from charlie_work import doctor

    fleet = tmp_path / "charlie-work"
    fleet.mkdir(parents=True)
    victim = fleet / filename
    content = "{}" if filename.endswith(".json") else "b: 1"
    victim.write_text(content, encoding="utf-8")
    redirected = tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work" / filename
    _patch_resolve_to_diverge(monkeypatch, victim, redirected)

    checks: list[tuple[bool, str, str]] = []

    def add(name: str, ok: bool, detail: str, *, severity: str = "error") -> None:
        checks.append((ok, detail, severity))

    doctor._check_fleet_dir_virtualization(add, fleet_dir_override=str(fleet))

    assert len(checks) == 1
    assert filename in checks[0][1]
    assert checks[0][2] == expected, f"{filename}: expected {expected}, got {checks[0][2]}"
    return checks[0][1]


def test_doctor_fleet_dir_check_is_error_for_forked_config_yaml(
    tmp_path: Path, monkeypatch: Any
) -> None:
    detail = _assert_severity(tmp_path, monkeypatch, "config.yaml", "error")
    assert "fleet file" in detail


def test_doctor_fleet_dir_check_is_warning_for_forked_non_state_file(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _assert_severity(tmp_path, monkeypatch, "notes.txt", "warning")
