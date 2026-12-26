from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from charlie_work.fleet_paths import fleet_dir
from charlie_work.logging_setup import (
    LOG_RETENTION_DAYS,
    _log_file_path,
    _prune_old_logs,
    configure_logging,
)


class _CollectingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def _clean_root_logger() -> Iterator[None]:
    saved_handlers = list(logging.root.handlers)
    saved_level = logging.root.level
    try:
        yield
    finally:
        for handler in logging.root.handlers:
            if handler not in saved_handlers:
                handler.close()
        logging.root.handlers = saved_handlers
        logging.root.level = saved_level


def test_log_file_path_embeds_utc_date_under_fleet_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(tmp_path / "fleet"))

    path = _log_file_path(datetime(2026, 7, 26, 3, 0, tzinfo=UTC))

    assert path == tmp_path / "fleet" / "logs" / "charlie-work-20260726.log"


def test_configure_logging_installs_stream_and_file_handlers_and_writes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _clean_root_logger: None,
) -> None:
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(tmp_path / "fleet"))
    logging.root.handlers = []

    configure_logging(verbose=False)

    file_handlers = [h for h in logging.root.handlers if isinstance(h, logging.FileHandler)]
    stream_handlers = [
        h
        for h in logging.root.handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    ]
    assert len(file_handlers) == 1, "expected exactly one FileHandler to be installed"
    assert stream_handlers, "stderr handler must still be present alongside the file handler"

    marker = "issue-646 census probe: n_alive=1 worktree=/tmp/x pid=1234 cap=2"
    logging.getLogger("charlie_work.workflow").info(marker)
    for handler in logging.root.handlers:
        handler.flush()

    expected_path = fleet_dir() / "logs" / f"charlie-work-{datetime.now(UTC):%Y%m%d}.log"
    assert expected_path == Path(file_handlers[0].baseFilename)
    content = expected_path.read_text(encoding="utf-8")
    assert marker in content


def test_configure_logging_is_idempotent_when_handlers_already_present(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _clean_root_logger: None,
) -> None:
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(tmp_path / "fleet"))
    logging.root.handlers = []
    sentinel = logging.NullHandler()
    logging.root.addHandler(sentinel)

    configure_logging(verbose=False)

    assert logging.root.handlers == [sentinel]
    assert not (tmp_path / "fleet" / "logs").exists()


def test_configure_logging_falls_back_to_stream_only_on_file_open_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _clean_root_logger: None,
) -> None:
    blocker_file = tmp_path / "blocker"
    blocker_file.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(blocker_file / "fleet"))
    logging.root.handlers = []

    collector = _CollectingHandler()
    setup_logger = logging.getLogger("charlie_work.logging_setup")
    setup_logger.addHandler(collector)
    try:
        configure_logging(verbose=False)
    finally:
        setup_logger.removeHandler(collector)

    assert any(isinstance(h, logging.StreamHandler) for h in logging.root.handlers)
    assert not any(isinstance(h, logging.FileHandler) for h in logging.root.handlers)
    assert any(
        "could not open charlie-work log file" in record.getMessage()
        for record in collector.records
    )


def test_prune_old_logs_deletes_stale_files_but_keeps_recent(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    stale = logs_dir / "charlie-work-20200101.log"
    recent = logs_dir / "charlie-work-20260726.log"
    other = logs_dir / "not-a-charlie-log.txt"
    for path in (stale, recent, other):
        path.write_text("x", encoding="utf-8")

    now = datetime.now(UTC).timestamp()
    stale_time = now - (LOG_RETENTION_DAYS + 1) * 86400
    recent_time = now - 86400
    os.utime(stale, (stale_time, stale_time))
    os.utime(recent, (recent_time, recent_time))
    os.utime(other, (stale_time, stale_time))

    _prune_old_logs(logs_dir)

    assert not stale.exists()
    assert recent.exists()
    assert other.exists(), "pruning must only touch charlie-work-*.log files"


def test_prune_old_logs_never_raises_on_missing_dir(tmp_path: Path) -> None:
    _prune_old_logs(tmp_path / "does-not-exist")
