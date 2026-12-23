from __future__ import annotations

import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from .fleet_paths import fleet_dir

LOG_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"

LOG_RETENTION_DAYS = 14

_LOG_FILENAME_GLOB = "charlie-work-*.log"


def _log_file_path(now: datetime | None = None) -> Path:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%d")
    return fleet_dir() / "logs" / f"charlie-work-{stamp}.log"


def _prune_old_logs(logs_dir: Path, *, retention_days: int = LOG_RETENTION_DAYS) -> None:
    try:
        if not logs_dir.is_dir():
            return
        cutoff = datetime.now(UTC).timestamp() - retention_days * 86400
        for path in logs_dir.glob(_LOG_FILENAME_GLOB):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue
    except OSError:
        return


def configure_logging(*, verbose: bool = False) -> None:
    if logging.root.handlers:
        return

    level = logging.DEBUG if verbose else logging.INFO
    formatter = logging.Formatter(LOG_FORMAT)

    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)

    try:
        logs_dir = fleet_dir() / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        _prune_old_logs(logs_dir)
        file_handler: logging.Handler | None = logging.FileHandler(
            _log_file_path(), mode="a", encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
    except OSError as exc:
        file_handler = None
        setup_error = exc
    else:
        setup_error = None

    handlers: list[logging.Handler] = [stream_handler]
    if file_handler is not None:
        handlers.append(file_handler)

    logging.basicConfig(level=level, handlers=handlers)

    if setup_error is not None:
        logging.getLogger(__name__).warning(
            "could not open charlie-work log file under %s -- continuing with stderr only: %s",
            fleet_dir() / "logs",
            setup_error,
        )
