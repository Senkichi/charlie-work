from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def read_state_snapshot(path: Path) -> dict[str, Any] | None:
    from . import state as _state

    if not path.exists():
        return _state.empty_state()

    data: Any = None
    for attempt in range(_state._LOAD_RETRY_ATTEMPTS):
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                data = json.load(handle)
        except (json.JSONDecodeError, LookupError, ValueError) as exc:
            logger.warning(
                "read_state_snapshot: %s is unreadable (%s: %s)",
                path,
                type(exc).__name__,
                exc,
            )
            return None
        except OSError as exc:
            if attempt < _state._LOAD_RETRY_ATTEMPTS - 1:
                time.sleep(_state._LOAD_RETRY_DELAY_SECONDS)
                continue
            logger.warning(
                "read_state_snapshot: %s could not be read after %d attempts (%s: %s)",
                path,
                _state._LOAD_RETRY_ATTEMPTS,
                type(exc).__name__,
                exc,
            )
            return None
        else:
            break

    if not isinstance(data, dict):
        return None
    data.setdefault("version", _state.STATE_VERSION)
    data.setdefault("generated_at", _state.utc_now())
    data.setdefault("issues", {})
    data.setdefault("prs", {})
    data.setdefault("events", [])
    data.setdefault("throttled_until", None)
    return data
