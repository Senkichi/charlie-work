"""Every writer of the cloud session record takes the record's advisory lock."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from _cloud_release_fixtures import ISSUE, newer_session_record, session_record
from charlie_work import state as fleet_state
from charlie_work.cloud_session import state

HOLD_SECONDS = 0.3


def _writes(path: Path) -> dict[str, Callable[[], object]]:
    return {
        "save": lambda: state.save(path, newer_session_record()),
        "save_finished": lambda: state.save_finished(path, session_record()),
    }


@pytest.mark.parametrize("writer", ["save", "save_finished"])
def test_a_writer_waits_while_another_process_holds_the_record(
    tmp_path: Path, writer: str
) -> None:
    path = state.state_path(tmp_path, ISSUE)
    state.save(path, session_record())
    before = path.read_bytes()
    thread = threading.Thread(target=_writes(path)[writer])

    with fleet_state.advisory_file_lock(path):
        thread.start()
        thread.join(timeout=HOLD_SECONDS)
        assert thread.is_alive()
        assert path.read_bytes() == before
    thread.join(timeout=10)

    assert not thread.is_alive()
    assert path.read_bytes() != before


@pytest.mark.parametrize("writer", ["save", "save_finished"])
def test_a_writer_that_cannot_get_the_lock_raises_and_leaves_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    path = state.state_path(tmp_path, ISSUE)
    state.save(path, session_record())
    before = path.read_bytes()
    monkeypatch.setattr(fleet_state, "_LOCK_TIMEOUT_SECONDS", 0.2)
    errors: list[BaseException] = []

    def attempt() -> None:
        try:
            _writes(path)[writer]()
        except fleet_state.StateLockBusy as exc:
            errors.append(exc)

    thread = threading.Thread(target=attempt)
    with fleet_state.advisory_file_lock(path):
        thread.start()
        thread.join(timeout=10)

    assert len(errors) == 1
    assert path.read_bytes() == before


def test_save_creates_the_sessions_directory(tmp_path: Path) -> None:
    path = state.state_path(tmp_path / "not" / "yet", ISSUE)

    state.save(path, session_record())

    assert state.load(path) == session_record()


def test_save_finished_finishes_the_session_it_was_given(tmp_path: Path) -> None:
    path = state.state_path(tmp_path, ISSUE)
    state.save(path, session_record())

    settled = state.save_finished(path, session_record())

    assert settled == session_record(finished=True)
    assert state.load(path) == session_record(finished=True)


@pytest.mark.parametrize(
    "on_disk",
    [
        pytest.param(newer_session_record(), id="a-newer-attempt"),
        pytest.param(replace(session_record(), attempt=2), id="the-same-session-other-attempt"),
        pytest.param(replace(session_record(), session_id="session_other"), id="another-session"),
        pytest.param(session_record(finished=True), id="already-finished"),
    ],
)
def test_save_finished_leaves_a_record_it_was_not_asked_about(
    tmp_path: Path, on_disk: state.CloudSessionState
) -> None:
    path = state.state_path(tmp_path, ISSUE)
    state.save(path, on_disk)
    before = path.read_bytes()

    settled = state.save_finished(path, session_record())

    assert settled == on_disk
    assert path.read_bytes() == before


def test_save_finished_reports_a_record_that_is_gone(tmp_path: Path) -> None:
    path = state.state_path(tmp_path, ISSUE)

    assert state.save_finished(path, session_record()) is None
    assert not path.exists()
