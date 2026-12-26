from __future__ import annotations

from pathlib import Path
from types import ModuleType

import pytest

from _script_loader import load_script_module
from charlie_work.instrumentation import _db_path, close_db, log_event, record_loop_pass


_SCRIPT_PATH = Path(__file__).parent.parent / "scripts" / "verify_events.py"


@pytest.fixture(autouse=True)
def _close_db_after_test(tmp_path: Path) -> None:
    yield
    close_db(tmp_path / "state.json")
    close_db(tmp_path / "nested" / "state.json")


def _run_verify_events(
    state_path: Path, script_path: Path = _SCRIPT_PATH
) -> tuple[int | None, ModuleType | None]:
    try:
        module = load_script_module(
            script_path,
            "verify_events_under_test",
            argv=["verify_events.py", str(state_path)],
        )
        return None, module
    except SystemExit as exc:
        return exc.code, None


def test_fails_when_state_path_does_not_exist(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    state_path = tmp_path / "nested" / "state.json"

    code, _ = _run_verify_events(state_path)

    captured = capsys.readouterr()
    assert code == 1
    assert "PASSED" not in captured.out
    assert str(state_path) in captured.err
    assert not (tmp_path / "nested").exists()
    assert not _db_path(state_path).exists()


def test_fails_when_events_db_absent(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text("{}")

    code, _ = _run_verify_events(state_path)

    captured = capsys.readouterr()
    assert code == 1
    assert "PASSED" not in captured.out
    assert str(_db_path(state_path)) in captured.err
    assert not _db_path(state_path).exists()


def test_fails_when_db_present_but_all_zero(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text("{}")
    from charlie_work.instrumentation import _get_db

    conn = _get_db(state_path)
    assert conn is not None
    close_db(state_path)
    assert _db_path(state_path).exists()

    code, _ = _run_verify_events(state_path)

    captured = capsys.readouterr()
    assert code == 1
    assert "PASSED" not in captured.out
    assert "zero events and zero loop passes" in captured.err


def test_passes_with_recorded_events(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text("{}")
    log_event(state_path, "test_event", {"key": "value"}, repo="test-repo")
    close_db(state_path)

    code, _ = _run_verify_events(state_path)

    captured = capsys.readouterr()
    assert code is None
    assert "=== Verification PASSED ===" in captured.out
    assert "Total events captured: 1" in captured.out


def test_passes_with_recorded_loop_pass_but_no_events(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    state_path = tmp_path / "state.json"
    state_path.write_text("{}")
    record_loop_pass(state_path, "cid-1", "2026-01-01T00:00:00Z")
    record_loop_pass(
        state_path,
        "cid-1",
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:01:00Z",
        ok=True,
        elapsed_seconds=60.0,
        error_count=0,
        merge_count=0,
        review_count=0,
    )
    close_db(state_path)

    code, _ = _run_verify_events(state_path)

    captured = capsys.readouterr()
    assert code is None
    assert "=== Verification PASSED ===" in captured.out
    assert "Loop passes recorded: 1" in captured.out


def test_loader_registers_module_before_exec_module(tmp_path: Path) -> None:
    synthetic_script = tmp_path / "synthetic_dataclass_script.py"
    synthetic_script.write_text(
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "\n"
        "\n"
        "@dataclass(frozen=True)\n"
        "class RegressionProbe:\n"
        "    value: int\n"
    )
    state_path = tmp_path / "state.json"

    code, module = _run_verify_events(state_path, script_path=synthetic_script)

    assert code is None
    assert module is not None
    probe = module.RegressionProbe(value=1)
    assert probe.value == 1
