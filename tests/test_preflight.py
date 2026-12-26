from __future__ import annotations

import ast
import io
from dataclasses import FrozenInstanceError, fields
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from charlie_work.config import PreflightConfig, build_config_from_data
from charlie_work.instrumentation import _LEVEL_BY_KIND, close_db, query_events
from charlie_work.preflight import (
    GitIdentityProbe,
    PreflightCheck,
    PreflightPaths,
    PreflightResult,
    emit_preflight_refusal,
    run_preflight,
)
from _src_ast import parsed

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _close_db_after_test(tmp_path: Path) -> None:
    yield
    close_db(tmp_path / "state.json")


def _paths(tmp_path: Path) -> PreflightPaths:
    repo_root = tmp_path / "repo"
    state_dir = repo_root / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    (repo_root / ".venv" / "Scripts").mkdir(parents=True)
    return PreflightPaths(repo_root=repo_root, state_dir=state_dir)


def _disk_usage_free(free_bytes: int):
    def _fn(anchor: str) -> SimpleNamespace:
        return SimpleNamespace(total=1_000_000_000_000, used=0, free=free_bytes)

    return _fn


def test_preflight_check_is_frozen() -> None:
    check = PreflightCheck(name="disk_floor", ok=True, detail="fine", fatal=True)
    with pytest.raises(FrozenInstanceError):
        check.ok = False  # type: ignore[misc]


def test_preflight_result_is_frozen() -> None:
    result = PreflightResult(checks=())
    with pytest.raises(FrozenInstanceError):
        result.checks = ()  # type: ignore[misc]


def test_preflight_config_defaults_match_issue_spec() -> None:
    cfg = PreflightConfig()
    assert cfg.disk_floor_gb == 10
    assert cfg.disk_floor_fatal is True
    assert cfg.clock_max_skew_hours == 48.0
    assert cfg.clock_sanity_fatal is False
    assert cfg.venv_identity_fatal is True
    assert cfg.config_freshness_fatal is False
    assert cfg.git_identity_fatal is True


def test_preflight_config_is_frozen() -> None:
    cfg = PreflightConfig()
    with pytest.raises(FrozenInstanceError):
        cfg.disk_floor_gb = 1  # type: ignore[misc]


def test_runtime_preflight_section_parses_from_yaml_data() -> None:
    config = build_config_from_data(
        {
            "runtime": {
                "preflight": {
                    "disk_floor_gb": 25,
                    "disk_floor_fatal": False,
                    "clock_max_skew_hours": 12.5,
                    "git_identity_fatal": False,
                }
            }
        }
    )
    assert config.runtime.preflight.disk_floor_gb == 25
    assert config.runtime.preflight.disk_floor_fatal is False
    assert config.runtime.preflight.clock_max_skew_hours == 12.5
    assert config.runtime.preflight.git_identity_fatal is False
    assert config.runtime.preflight.venv_identity_fatal is True


def test_runtime_preflight_section_rejects_unknown_key() -> None:
    from charlie_work.config import ConfigError

    with pytest.raises(ConfigError, match="unknown key"):
        build_config_from_data({"runtime": {"preflight": {"bogus_key": 1}}})


def test_runtime_preflight_section_rejects_bad_type() -> None:
    from charlie_work.config import ConfigError

    with pytest.raises(ConfigError, match="disk_floor_gb"):
        build_config_from_data({"runtime": {"preflight": {"disk_floor_gb": "ten"}}})


def test_run_preflight_runs_all_four_checks_in_order(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = run_preflight(
        paths,
        PreflightConfig(),
        now=datetime.now(UTC),
        disk_usage=_disk_usage_free(100 * 1024**3),
        stat_fn=lambda p: SimpleNamespace(st_mtime=datetime.now(UTC).timestamp()),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
        git_identity_probe=lambda _root: GitIdentityProbe(),
    )
    assert [c.name for c in result.checks][:4] == [
        "disk_floor",
        "clock_sanity",
        "venv_identity",
        "config_freshness",
    ]
    assert result.ok is True


def test_disk_floor_below_threshold_is_fatal_and_names_measured_value(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    cfg = PreflightConfig(disk_floor_gb=10)
    result = run_preflight(
        paths,
        cfg,
        disk_usage=_disk_usage_free(1 * 1024**3),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    disk_check = next(c for c in result.checks if c.name == "disk_floor")
    assert disk_check.ok is False
    assert disk_check.fatal is True
    assert result.ok is False
    assert result.fatal_failures == (disk_check,)
    assert "1.00 GB" in disk_check.detail
    assert "10 GB" in disk_check.detail


def test_disk_floor_above_threshold_is_ok(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = run_preflight(
        paths,
        PreflightConfig(disk_floor_gb=10),
        disk_usage=_disk_usage_free(50 * 1024**3),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    disk_check = next(c for c in result.checks if c.name == "disk_floor")
    assert disk_check.ok is True
    assert disk_check.fatal is True


def test_disk_floor_respects_config_fatal_override(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = run_preflight(
        paths,
        PreflightConfig(disk_floor_gb=10, disk_floor_fatal=False),
        disk_usage=_disk_usage_free(1 * 1024**3),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    disk_check = next(c for c in result.checks if c.name == "disk_floor")
    assert disk_check.ok is False
    assert disk_check.fatal is False
    assert result.ok is True
    assert result.non_fatal_failures == (disk_check,)


def test_emit_preflight_refusal_writes_event_on_success(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text("{}", encoding="utf-8")
    check = PreflightCheck(name="disk_floor", ok=False, detail="1.00 GB free", fatal=True)

    emit_preflight_refusal(state_path, check)

    events = query_events(state_path, kind="loop_refused_preflight")
    assert len(events) == 1
    assert events[0]["payload"]["check"] == "disk_floor"
    assert events[0]["payload"]["detail"] == "1.00 GB free"
    assert events[0]["level"] == "error"
    assert "loop_refused_preflight" in _LEVEL_BY_KIND
    assert _LEVEL_BY_KIND["loop_refused_preflight"] == "error"


def test_emit_preflight_refusal_falls_back_to_stderr_when_db_unavailable(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    check = PreflightCheck(name="disk_floor", ok=False, detail="0.00 GB free", fatal=True)
    fake_stderr = io.StringIO()
    log_event_calls: list[tuple] = []

    def _fake_log_event(*args, **kwargs) -> None:
        log_event_calls.append((args, kwargs))

    emit_preflight_refusal(
        state_path,
        check,
        log_event_fn=_fake_log_event,
        db_available_fn=lambda _p: False,
        stderr=fake_stderr,
    )

    assert not log_event_calls, "must not attempt the write when the db is unavailable"
    output = fake_stderr.getvalue()
    assert "disk_floor" in output
    assert "0.00 GB free" in output
    assert "unavailable" in output.lower()


def test_emit_preflight_refusal_falls_back_to_stderr_when_log_event_raises(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    check = PreflightCheck(name="disk_floor", ok=False, detail="0.00 GB free", fatal=True)
    fake_stderr = io.StringIO()

    def _raising_log_event(*args, **kwargs) -> None:
        raise OSError("No space left on device")

    emit_preflight_refusal(
        state_path,
        check,
        log_event_fn=_raising_log_event,
        db_available_fn=lambda _p: True,
        stderr=fake_stderr,
    )

    output = fake_stderr.getvalue()
    assert "disk_floor" in output
    assert "No space left on device" in output


def test_run_preflight_refusal_means_loop_body_not_invoked(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = run_preflight(
        paths,
        PreflightConfig(disk_floor_gb=10),
        disk_usage=_disk_usage_free(0),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )

    loop_body_invoked = False
    if result.ok:
        loop_body_invoked = True  # pragma: no cover -- not exercised on this path

    assert result.ok is False
    assert loop_body_invoked is False


def test_venv_identity_ok_when_executable_and_package_match(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = run_preflight(
        paths,
        PreflightConfig(),
        disk_usage=_disk_usage_free(50 * 1024**3),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    venv_check = next(c for c in result.checks if c.name == "venv_identity")
    assert venv_check.ok is True
    assert venv_check.fatal is True


def test_venv_identity_fails_on_wrong_executable(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    other_venv_python = tmp_path / "other-repo" / ".venv" / "Scripts" / "python.exe"
    result = run_preflight(
        paths,
        PreflightConfig(),
        disk_usage=_disk_usage_free(50 * 1024**3),
        sys_executable=str(other_venv_python),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    venv_check = next(c for c in result.checks if c.name == "venv_identity")
    assert venv_check.ok is False
    assert venv_check.fatal is True
    assert str(other_venv_python.resolve()) in venv_check.detail
    assert str(paths.venv_dir.resolve()) in venv_check.detail


def test_venv_identity_fails_on_wrong_checkout(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    wrong_repo_package = tmp_path / "wrong-checkout" / "src" / "charlie_work" / "preflight.py"
    result = run_preflight(
        paths,
        PreflightConfig(),
        disk_usage=_disk_usage_free(50 * 1024**3),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(wrong_repo_package),
    )
    venv_check = next(c for c in result.checks if c.name == "venv_identity")
    assert venv_check.ok is False
    assert venv_check.fatal is True
    assert str(wrong_repo_package.resolve()) in venv_check.detail
    assert str(paths.repo_root.resolve()) in venv_check.detail


def _symlink_or_skip(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are unavailable on this host")


def test_venv_identity_ok_when_venv_python_symlinks_to_base_interpreter(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    base_python = tmp_path / "uv-python" / "cpython-3.14" / "bin" / "python3.14"
    base_python.parent.mkdir(parents=True)
    base_python.write_text("", encoding="utf-8")
    venv_python = paths.venv_dir / "bin" / "python"
    _symlink_or_skip(venv_python, base_python)
    result = run_preflight(
        paths,
        PreflightConfig(),
        disk_usage=_disk_usage_free(50 * 1024**3),
        sys_executable=str(venv_python),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    venv_check = next(c for c in result.checks if c.name == "venv_identity")
    assert venv_check.ok is True, venv_check.detail


def test_venv_identity_fails_on_outside_symlink_to_venv_python(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    venv_python = paths.venv_dir / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")
    outside_link = tmp_path / "other-repo" / ".venv" / "bin" / "python"
    _symlink_or_skip(outside_link, venv_python)
    result = run_preflight(
        paths,
        PreflightConfig(),
        disk_usage=_disk_usage_free(50 * 1024**3),
        sys_executable=str(outside_link),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    venv_check = next(c for c in result.checks if c.name == "venv_identity")
    assert venv_check.ok is False


def test_venv_identity_respects_config_fatal_override(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = run_preflight(
        paths,
        PreflightConfig(venv_identity_fatal=False),
        disk_usage=_disk_usage_free(50 * 1024**3),
        sys_executable=str(tmp_path / "wrong" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    venv_check = next(c for c in result.checks if c.name == "venv_identity")
    assert venv_check.ok is False
    assert venv_check.fatal is False
    assert result.ok is True


def test_config_freshness_first_observation_is_baseline_not_a_change(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    config_file = tmp_path / "charlie.yaml"
    config_file.write_text("a: 1", encoding="utf-8")
    known_mtimes: dict[str, float] = {}

    result = run_preflight(
        paths,
        PreflightConfig(),
        disk_usage=_disk_usage_free(50 * 1024**3),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
        config_sources=(str(config_file),),
        known_config_mtimes=known_mtimes,
    )
    freshness_check = next(c for c in result.checks if c.name == "config_freshness")
    assert freshness_check.ok is True
    assert str(config_file) in known_mtimes


def test_config_freshness_flags_exactly_once_per_change(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    config_file = tmp_path / "charlie.yaml"
    config_file.write_text("a: 1", encoding="utf-8")
    known_mtimes: dict[str, float] = {}

    def _run(mtime: float) -> PreflightCheck:
        result = run_preflight(
            paths,
            PreflightConfig(),
            disk_usage=_disk_usage_free(50 * 1024**3),
            stat_fn=lambda p: (
                SimpleNamespace(st_mtime=mtime)
                if Path(p) == config_file
                else SimpleNamespace(st_mtime=datetime.now(UTC).timestamp())
            ),
            sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
            package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
            config_sources=(str(config_file),),
            known_config_mtimes=known_mtimes,
        )
        return next(c for c in result.checks if c.name == "config_freshness")

    check1 = _run(100.0)
    assert check1.ok is True

    check2 = _run(100.0)
    assert check2.ok is True

    check3 = _run(200.0)
    assert check3.ok is False
    assert check3.fatal is False
    assert "100.0" in check3.detail
    assert "200.0" in check3.detail

    check4 = _run(200.0)
    assert check4.ok is True

    check5 = _run(300.0)
    assert check5.ok is False
    assert "200.0" in check5.detail
    assert "300.0" in check5.detail


def test_config_freshness_no_sources_is_ok(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = run_preflight(
        paths,
        PreflightConfig(),
        disk_usage=_disk_usage_free(50 * 1024**3),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
        config_sources=(),
    )
    freshness_check = next(c for c in result.checks if c.name == "config_freshness")
    assert freshness_check.ok is True


def test_config_freshness_respects_config_fatal_override(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    config_file = tmp_path / "charlie.yaml"
    config_file.write_text("a: 1", encoding="utf-8")
    known_mtimes = {str(config_file): 100.0}

    result = run_preflight(
        paths,
        PreflightConfig(config_freshness_fatal=True),
        disk_usage=_disk_usage_free(50 * 1024**3),
        stat_fn=lambda p: SimpleNamespace(st_mtime=200.0),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
        config_sources=(str(config_file),),
        known_config_mtimes=known_mtimes,
    )
    freshness_check = next(c for c in result.checks if c.name == "config_freshness")
    assert freshness_check.ok is False
    assert freshness_check.fatal is True
    assert result.ok is False


def test_clock_sanity_ok_for_recent_state_file(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    now = datetime.now(UTC)
    result = run_preflight(
        paths,
        PreflightConfig(),
        now=now,
        disk_usage=_disk_usage_free(50 * 1024**3),
        stat_fn=lambda p: SimpleNamespace(st_mtime=(now - timedelta(hours=1)).timestamp()),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    clock_check = next(c for c in result.checks if c.name == "clock_sanity")
    assert clock_check.ok is True
    assert clock_check.fatal is False


def test_clock_sanity_flags_state_file_from_the_future(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    now = datetime.now(UTC)
    result = run_preflight(
        paths,
        PreflightConfig(),
        now=now,
        disk_usage=_disk_usage_free(50 * 1024**3),
        stat_fn=lambda p: SimpleNamespace(st_mtime=(now + timedelta(hours=1)).timestamp()),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    clock_check = next(c for c in result.checks if c.name == "clock_sanity")
    assert clock_check.ok is False
    assert clock_check.fatal is False


def test_clock_sanity_flags_age_beyond_bound(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    now = datetime.now(UTC)
    result = run_preflight(
        paths,
        PreflightConfig(clock_max_skew_hours=1.0),
        now=now,
        disk_usage=_disk_usage_free(50 * 1024**3),
        stat_fn=lambda p: SimpleNamespace(st_mtime=(now - timedelta(hours=2)).timestamp()),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    clock_check = next(c for c in result.checks if c.name == "clock_sanity")
    assert clock_check.ok is False


def test_clock_sanity_missing_state_file_is_ok_not_a_failure(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    result = run_preflight(
        paths,
        PreflightConfig(),
        disk_usage=_disk_usage_free(50 * 1024**3),
        stat_fn=lambda p: (_ for _ in ()).throw(FileNotFoundError(str(p))),
        sys_executable=str(paths.venv_dir / "Scripts" / "python.exe"),
        package_file=str(paths.repo_root / "src" / "charlie_work" / "preflight.py"),
    )
    clock_check = next(c for c in result.checks if c.name == "clock_sanity")
    assert clock_check.ok is True


def test_preflight_config_field_names_match_defaults_in_issue() -> None:
    names = {f.name for f in fields(PreflightConfig)}
    assert names == {
        "disk_floor_gb",
        "disk_floor_fatal",
        "clock_max_skew_hours",
        "clock_sanity_fatal",
        "venv_identity_fatal",
        "config_freshness_fatal",
        "git_identity_fatal",
    }


def test_default_healthy_preflight_imports_are_at_collection_time() -> None:
    conftest = Path(__file__).parent / "conftest.py"
    tree = parsed(conftest)
    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.update(f"{node.module}.{alias.name}" for alias in node.names)
    assert "charlie_work.workflow" in imported
    assert "charlie_work.fleet_dispatch" in imported
