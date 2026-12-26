from __future__ import annotations

import logging
import os
import pathlib
import sys
from pathlib import Path
from typing import Any, Iterator

import pytest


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


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_administrative_share_form_pins_literal_route_strings() -> None:
    from charlie_work import fleet_paths

    pinned = fleet_paths._administrative_share_form(Path(r"C:\Users\x\AppData\Local\charlie-work"))
    assert pinned is not None
    assert pinned == Path(r"\\localhost\C$\Users\x\AppData\Local\charlie-work")

    unc_input = Path(r"\\otherhost\share\charlie-work")
    assert fleet_paths._administrative_share_form(unc_input) is None
    drive_root = Path(r"C:\\")
    assert fleet_paths._administrative_share_form(drive_root) is None
    relative = Path(r"charlie-work")
    assert fleet_paths._administrative_share_form(relative) is None
    driveless_rooted = Path(r"\AppData\Local\charlie-work")
    assert fleet_paths._administrative_share_form(driveless_rooted) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_drive_letter_form_maps_the_share_route_to_the_drive_letter() -> None:
    from charlie_work import fleet_paths

    share = Path(r"\\localhost\C$\Users\x\AppData\Local\charlie-work")
    expected = Path(r"C:\Users\x\AppData\Local\charlie-work")
    assert fleet_paths._drive_letter_form(share) == expected

    routed = fleet_paths._administrative_share_form(expected)
    assert routed is not None
    assert fleet_paths._drive_letter_form(routed) == expected
    assert fleet_paths._drive_letter_form(Path(r"\\localhost\D$")) == Path(r"D:\\")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
@pytest.mark.parametrize(
    "spelling",
    [
        r"C:\Users\x\charlie-work",
        r"\\server\share\x",
        r"\\localhost\share\x",
    ],
)
def test_drive_letter_form_leaves_everything_else_unchanged(spelling: str) -> None:
    from charlie_work import fleet_paths

    assert fleet_paths._drive_letter_form(Path(spelling)) == Path(spelling)


def _routing_fixture(
    monkeypatch: Any, tmp_path: Path, fleet_json_content: str = "{}"
) -> "tuple[Path, Path, Path]":
    import sys as _sys

    localappdata = tmp_path / "AppData" / "Local"
    literal = localappdata / "charlie-work"
    literal.mkdir(parents=True)
    fleet_json = literal / "fleet.json"
    fleet_json.write_text(fleet_json_content, encoding="utf-8")
    redirected = localappdata / "Packages" / "app" / "LocalCache" / "charlie-work" / "fleet.json"
    _patch_resolve_to_diverge(monkeypatch, fleet_json, redirected)
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.delenv("CHARLIE_WORK_FLEET_DIR", raising=False)
    monkeypatch.setattr(_sys, "platform", "win32")
    return literal, fleet_json, redirected


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_routes_to_administrative_share_when_route_exists(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import fleet_paths

    literal, _fleet_json, _redirected = _routing_fixture(monkeypatch, tmp_path)

    admin_dir = fleet_paths._administrative_share_form(literal)
    assert admin_dir is not None
    real_exists = pathlib.Path.exists

    def fake_exists(self: Path) -> bool:
        probe = os.path.normcase(os.fspath(self))
        if str(self).lower().startswith("\\\\localhost\\"):
            return probe == os.path.normcase(os.fspath(admin_dir))
        return real_exists(self)

    monkeypatch.setattr(pathlib.Path, "exists", fake_exists)

    routed = fleet_paths.fleet_dir()
    assert os.path.normcase(str(routed)) == os.path.normcase(str(admin_dir))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_returns_literal_when_administrative_share_absent(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import fleet_paths

    literal, _fleet_json, _redirected = _routing_fixture(monkeypatch, tmp_path)

    real_exists = pathlib.Path.exists

    def fake_exists(self: Path) -> bool:
        if str(self).lower().startswith("\\\\localhost\\"):
            return False
        return real_exists(self)

    monkeypatch.setattr(pathlib.Path, "exists", fake_exists)

    assert fleet_paths.fleet_dir() == literal


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_returns_literal_when_admin_share_probe_raises_oserror(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import fleet_paths

    literal, _fleet_json, _redirected = _routing_fixture(monkeypatch, tmp_path)

    def raising_exists(self: Path) -> bool:
        raise OSError("simulated share probe failure")

    monkeypatch.setattr(pathlib.Path, "exists", raising_exists)

    assert fleet_paths.fleet_dir() == literal


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_env_and_override_bypass_routing(tmp_path: Path, monkeypatch: Any) -> None:
    from charlie_work import fleet_paths

    def _pin_forked_and_routable(dir_pinned: Path) -> None:
        forked = dir_pinned / "config.yaml"
        forked.write_text("b: 1", encoding="utf-8")
        _patch_resolve_to_diverge(
            monkeypatch, dir_pinned / "config.yaml", dir_pinned / "Packages" / "fork"
        )
        admin_dir = fleet_paths._administrative_share_form(dir_pinned)
        assert admin_dir is not None
        real_exists = pathlib.Path.exists

        def fake_exists(self: Path) -> bool:
            probe = os.path.normcase(os.path.abspath(os.fspath(self)))
            if probe.startswith("\\\\localhost\\"):
                return probe == os.path.normcase(os.path.abspath(os.fspath(admin_dir)))
            return real_exists(self)

        monkeypatch.setattr(pathlib.Path, "exists", fake_exists)

    pinned = tmp_path / "pinned-fleet-dir"
    pinned.mkdir()
    _pin_forked_and_routable(pinned)
    routed = fleet_paths.fleet_dir(override=str(pinned))
    assert routed == pinned
    assert not str(routed).lower().startswith("\\\\localhost\\")

    env_pinned = tmp_path / "env-fleet-dir"
    env_pinned.mkdir()
    _pin_forked_and_routable(env_pinned)
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(env_pinned))
    routed_env = fleet_paths.fleet_dir()
    assert routed_env == env_pinned
    assert not str(routed_env).lower().startswith("\\\\localhost\\")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_route_warning_logged_once_per_process(
    tmp_path: Path, monkeypatch: Any, caplog: Any
) -> None:
    from charlie_work import fleet_paths

    literal, _fleet_json, _redirected = _routing_fixture(monkeypatch, tmp_path)

    admin_dir = fleet_paths._administrative_share_form(literal)
    assert admin_dir is not None
    real_exists = pathlib.Path.exists

    def fake_exists(self: Path) -> bool:
        probe = os.path.normcase(os.fspath(self))
        if str(self).lower().startswith("\\\\localhost\\"):
            return probe == os.path.normcase(os.fspath(admin_dir))
        return real_exists(self)

    monkeypatch.setattr(pathlib.Path, "exists", fake_exists)

    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_paths"):
        fleet_paths.fleet_dir()
        fleet_paths.fleet_dir()

    route_warnings = [
        record.message for record in caplog.records if "per-file virtualization" in record.message
    ]
    assert len(route_warnings) == 1
    assert str(literal) in route_warnings[0]
    assert "localhost" in route_warnings[0]
    assert "#2806" in route_warnings[0]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_route_probe_scans_once_within_ttl_and_reprobes_after_expiry(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import fleet_paths

    literal, _fleet_json, _redirected = _routing_fixture(monkeypatch, tmp_path)

    admin_dir = fleet_paths._administrative_share_form(literal)
    assert admin_dir is not None
    real_exists = pathlib.Path.exists

    def fake_exists(self: Path) -> bool:
        probe = os.path.normcase(os.fspath(self))
        if str(self).lower().startswith("\\\\localhost\\"):
            return probe == os.path.normcase(os.fspath(admin_dir))
        return real_exists(self)

    monkeypatch.setattr(pathlib.Path, "exists", fake_exists)

    scans: list[Path] = []
    real_findings = fleet_paths._fleet_file_findings

    def counting_findings(literal_: Path) -> "list[tuple[Path, Path]]":
        scans.append(literal_)
        return real_findings(literal_)

    monkeypatch.setattr(fleet_paths, "_fleet_file_findings", counting_findings)

    clock = [1000.0]

    def fake_monotonic() -> float:
        return clock[0]

    monkeypatch.setattr(fleet_paths, "_MONOTONIC", fake_monotonic)

    first = fleet_paths.fleet_dir()
    second = fleet_paths.fleet_dir()
    assert os.path.normcase(str(first)) == os.path.normcase(str(admin_dir))
    assert second == first
    assert len(scans) == 1, "two fleet_dir() calls inside the TTL must scan once"

    clock[0] = 1000.0 + fleet_paths._FLEET_PROBE_CACHE_TTL_SECONDS + 0.001
    third = fleet_paths.fleet_dir()
    assert third == first
    assert len(scans) == 2, "a call after TTL expiry must re-probe the fleet dir"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_route_exist_stat_runs_once_per_ttl(tmp_path: Path, monkeypatch: Any) -> None:
    from charlie_work import fleet_paths

    literal, _fleet_json, _redirected = _routing_fixture(monkeypatch, tmp_path)

    admin_dir = fleet_paths._administrative_share_form(literal)
    assert admin_dir is not None
    probes: list[Path] = []
    real_exists = pathlib.Path.exists

    def fake_exists(self: Path) -> bool:
        if str(self).lower().startswith("\\\\localhost\\"):
            probes.append(self)
            return os.path.normcase(os.fspath(self)) == os.path.normcase(os.fspath(admin_dir))
        return real_exists(self)

    monkeypatch.setattr(pathlib.Path, "exists", fake_exists)

    clock = [1000.0]

    def fake_monotonic() -> float:
        return clock[0]

    monkeypatch.setattr(fleet_paths, "_MONOTONIC", fake_monotonic)

    first = fleet_paths.fleet_dir()
    second = fleet_paths.fleet_dir()
    assert os.path.normcase(str(first)) == os.path.normcase(str(admin_dir))
    assert second == first
    assert len(probes) == 1, (
        "two fleet_dir() calls inside the TTL must stat the localhost admin share once"
    )

    clock[0] = 1000.0 + fleet_paths._FLEET_PROBE_CACHE_TTL_SECONDS + 0.001
    third = fleet_paths.fleet_dir()
    assert os.path.normcase(str(third)) == os.path.normcase(str(admin_dir))
    assert len(probes) == 2, (
        "a fleet_dir() call after TTL expiry must re-stat the localhost admin share"
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_route_cache_reprobes_after_mid_session_fork_appears(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import fleet_paths

    localappdata = tmp_path / "AppData" / "Local"
    literal = localappdata / "charlie-work"
    literal.mkdir(parents=True)
    (literal / "config.yaml").write_text("b: 1", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.delenv("CHARLIE_WORK_FLEET_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")

    clock = [1000.0]

    def fake_monotonic() -> float:
        return clock[0]

    monkeypatch.setattr(fleet_paths, "_MONOTONIC", fake_monotonic)

    no_fork = fleet_paths.fleet_dir()
    assert no_fork == literal

    forked = literal / "state.json"
    forked.write_text("{}", encoding="utf-8")
    redirected = localappdata / "Packages" / "app" / "LocalCache" / "charlie-work" / "state.json"
    _patch_resolve_to_diverge(monkeypatch, forked, redirected)

    real_exists = pathlib.Path.exists
    admin_dir = fleet_paths._administrative_share_form(literal)
    assert admin_dir is not None

    def no_share_exists(self: Path) -> bool:
        if str(self).lower().startswith("\\\\localhost\\"):
            return False
        return real_exists(self)

    monkeypatch.setattr(pathlib.Path, "exists", no_share_exists)

    still_cached = fleet_paths.fleet_dir()
    assert still_cached == literal, "inside the TTL the old decision is kept"

    clock[0] = 1000.0 + fleet_paths._FLEET_PROBE_CACHE_TTL_SECONDS + 0.001
    refreshed = fleet_paths.fleet_dir()
    assert refreshed == literal, "no route on this host: literal kept, but re-probed"

    def routable_exists(self: Path) -> bool:
        probe = os.path.normcase(os.fspath(self))
        if str(self).lower().startswith("\\\\localhost\\"):
            return probe == os.path.normcase(os.fspath(admin_dir))
        return real_exists(self)

    monkeypatch.setattr(pathlib.Path, "exists", routable_exists)

    clock[0] += fleet_paths._FLEET_PROBE_CACHE_TTL_SECONDS + 0.001
    routed_later = fleet_paths.fleet_dir()
    assert os.path.normcase(str(routed_later)) == os.path.normcase(str(admin_dir))


def test_warn_on_write_directory_probe_scans_once_within_ttl_and_reprobes_after_expiry(
    tmp_path: Path, monkeypatch: Any, caplog: Any
) -> None:
    from charlie_work import fleet_paths
    from charlie_work.fleet_paths import warn_fleet_dir_virtualization_on_write

    fleet = tmp_path / "charlie-work"
    fleet.mkdir(parents=True)
    fleet_json = fleet / "fleet.json"
    fleet_json.write_text("{}", encoding="utf-8")
    redirected = (
        tmp_path / "Packages" / "app" / "LocalCache" / "Local" / "charlie-work" / "fleet.json"
    )
    _patch_resolve_to_diverge(monkeypatch, fleet_json, redirected)

    scans: list[Path] = []
    real_findings = fleet_paths._fleet_file_findings

    def counting_findings(literal_: Path) -> "list[tuple[Path, Path]]":
        scans.append(literal_)
        return real_findings(literal_)

    monkeypatch.setattr(fleet_paths, "_fleet_file_findings", counting_findings)

    clock = [1000.0]

    def fake_monotonic() -> float:
        return clock[0]

    monkeypatch.setattr(fleet_paths, "_MONOTONIC", fake_monotonic)

    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_paths"):
        warn_fleet_dir_virtualization_on_write(fleet, context="writing test-a")
        warn_fleet_dir_virtualization_on_write(fleet, context="writing test-b")

    assert len(scans) == 1, "two write-guard calls inside the TTL must scan once"
    assert len(caplog.records) == 2, "the cache skips the scan, not the warning"

    clock[0] = 1000.0 + fleet_paths._FLEET_PROBE_CACHE_TTL_SECONDS + 0.001
    with caplog.at_level(logging.WARNING, logger="charlie_work.fleet_paths"):
        warn_fleet_dir_virtualization_on_write(fleet, context="writing test-c")

    assert len(scans) == 2, "a write-guard call after TTL expiry must re-probe the fleet dir"
    assert any("test-c" in record.message for record in caplog.records)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only behavior (UNC skip)")
def test_warn_on_write_skips_per_file_probe_for_unc_directory(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import fleet_paths
    from charlie_work.fleet_paths import warn_fleet_dir_virtualization_on_write

    unc_dir = fleet_paths._administrative_share_form(tmp_path / "charlie-work")
    assert unc_dir is not None

    def raising_resolve(self, *args, **kwargs):
        raise OSError("simulated unresolvable path")

    monkeypatch.setattr(pathlib.Path, "resolve", raising_resolve)
    monkeypatch.setattr(pathlib.Path, "is_dir", lambda self, *args, **kwargs: True, raising=True)

    probe_calls: list[Path] = []

    def spy_findings(literal_: Path) -> "list[tuple[Path, Path]]":
        probe_calls.append(literal_)
        return []

    monkeypatch.setattr(fleet_paths, "_fleet_file_findings", spy_findings)

    warn_fleet_dir_virtualization_on_write(unc_dir, context="writing routed state")

    assert probe_calls == [], "the per-file probe must be skipped for a UNC directory"


def test_warn_on_write_swallows_is_dir_oserror(tmp_path: Path, monkeypatch: Any) -> None:
    from charlie_work.fleet_paths import warn_fleet_dir_virtualization_on_write

    guarded_dir = tmp_path / "charlie-work"
    guarded_dir.mkdir()

    def raising_is_dir(self: Path, *args: Any, **kwargs: Any) -> bool:
        raise OSError("simulated access denied / bad reparse point")

    monkeypatch.setattr(pathlib.Path, "is_dir", raising_is_dir)

    warn_fleet_dir_virtualization_on_write(guarded_dir, context="writing guarded state")


def _default_dir_fixture(monkeypatch: Any, tmp_path: Path, forked: bool) -> Path:
    localappdata = tmp_path / "AppData" / "Local"
    literal = localappdata / "charlie-work"
    literal.mkdir(parents=True)
    if forked:
        fleet_json = literal / "fleet.json"
        fleet_json.write_text("{}", encoding="utf-8")
        redirected = (
            localappdata / "Packages" / "app" / "LocalCache" / "charlie-work" / "fleet.json"
        )
        _patch_resolve_to_diverge(monkeypatch, fleet_json, redirected)
    else:
        (literal / "notes.txt").write_text("x", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(localappdata))
    monkeypatch.delenv("CHARLIE_WORK_FLEET_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    return literal


def _fake_fleet_clock_and_probes(
    monkeypatch: Any, fleet_paths: Any
) -> "tuple[list[Path], list[float]]":
    probes: list[Path] = []
    real_exists = pathlib.Path.exists

    def fake_exists(self: Path) -> bool:
        if str(self).lower().startswith("\\\\localhost\\"):
            probes.append(self)
            return False
        return real_exists(self)

    monkeypatch.setattr(pathlib.Path, "exists", fake_exists)
    clock = [1000.0]

    def fake_monotonic() -> float:
        return clock[0]

    monkeypatch.setattr(fleet_paths, "_MONOTONIC", fake_monotonic)
    return probes, clock


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_after_write_guard_makes_no_route_stat_without_fork(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import fleet_paths
    from charlie_work.fleet_paths import warn_fleet_dir_virtualization_on_write

    unforked = _default_dir_fixture(monkeypatch, tmp_path / "unforked", forked=False)
    probes, _clock = _fake_fleet_clock_and_probes(monkeypatch, fleet_paths)
    warn_fleet_dir_virtualization_on_write(unforked, context="writing unforked")
    assert fleet_paths.fleet_dir() == unforked
    assert probes == [], (
        "an unforked generation must resolve an unprobed route slot to None "
        "without statting the localhost admin share"
    )

    forked = _default_dir_fixture(monkeypatch, tmp_path / "forked", forked=True)
    count_before = len(probes)
    warn_fleet_dir_virtualization_on_write(forked, context="writing forked")
    assert fleet_paths.fleet_dir() == forked
    assert len(probes) - count_before == 1, (
        "a forked generation refreshed by the write guard first must stat the "
        "localhost admin share exactly once on the first fleet_dir() call"
    )
    assert fleet_paths.fleet_dir() == forked
    assert len(probes) - count_before == 1, "a second fleet_dir() inside the TTL adds no probe"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only test")
def test_fleet_dir_cold_probe_makes_no_route_stat_without_fork(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from charlie_work import fleet_paths

    unforked = _default_dir_fixture(monkeypatch, tmp_path / "unforked", forked=False)
    probes, clock = _fake_fleet_clock_and_probes(monkeypatch, fleet_paths)
    assert fleet_paths.fleet_dir() == unforked
    assert probes == [], "a cold unforked fleet_dir() must not stat the localhost admin share"
    clock[0] = 1000.0 + fleet_paths._FLEET_PROBE_CACHE_TTL_SECONDS + 0.001
    assert fleet_paths.fleet_dir() == unforked
    assert probes == [], "an unforked fleet_dir() after TTL expiry must still make zero probes"

    forked = _default_dir_fixture(monkeypatch, tmp_path / "forked", forked=True)
    count_before = len(probes)
    assert fleet_paths.fleet_dir() == forked
    assert len(probes) - count_before == 1, (
        "a cold forked fleet_dir() must stat the localhost admin share exactly once"
    )
    assert fleet_paths.fleet_dir() == forked
    assert len(probes) - count_before == 1, "a second fleet_dir() inside the TTL adds no probe"
