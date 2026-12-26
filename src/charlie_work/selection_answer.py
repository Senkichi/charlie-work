from __future__ import annotations

import json
import logging
import threading
from collections import OrderedDict
from collections.abc import Callable, Hashable
from pathlib import Path
from typing import TypeVar

from .atomic_write import write_json_atomic

logger = logging.getLogger(__name__)

T = TypeVar("T")

Answer = tuple[str, str]

MEMO_LIMIT = 256

_memo: OrderedDict[tuple[str, Hashable], object] = OrderedDict()
_memo_lock = threading.Lock()


def once_per_pass(key: Hashable, compute: Callable[[], T]) -> T:
    from .instrumentation import current_correlation_id

    correlation_id = current_correlation_id()
    if correlation_id is None:
        return compute()
    memo_key = (correlation_id, key)
    with _memo_lock:
        if memo_key in _memo:
            return _memo[memo_key]  # type: ignore[return-value]
    value = compute()
    with _memo_lock:
        _memo[memo_key] = value
        while len(_memo) > MEMO_LIMIT:
            _memo.popitem(last=False)
    return value


def load_answer(path: Path) -> Answer | None:
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, LookupError, ValueError):
        logger.warning(
            "worker-selection answer baseline %s unreadable; treating as nothing reported "
            "(an unavailable answer reports once more)",
            path,
        )
        return None
    recorded = data.get("answer") if isinstance(data, dict) else None
    if not isinstance(recorded, dict):
        return None
    reason, detail = recorded.get("reason"), recorded.get("detail")
    if not isinstance(reason, str) or not isinstance(detail, str):
        return None
    return reason, detail


def settle_answer(path: Path, answer: Answer | None) -> bool:
    from .state import StateLockBusy, advisory_file_lock, utc_now

    try:
        if load_answer(path) == answer:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        with advisory_file_lock(path):
            if load_answer(path) == answer:
                return False
            write_json_atomic(
                path,
                {
                    "version": 1,
                    "generated_at": utc_now(),
                    "answer": None
                    if answer is None
                    else {"reason": answer[0], "detail": answer[1]},
                },
            )
            return answer is not None
    except (StateLockBusy, OSError) as exc:
        logger.warning(
            "worker-selection answer baseline write failed at %s; reporting this "
            "observation without a baseline (%s)",
            path,
            exc,
        )
        return answer is not None


__all__ = ["Answer", "MEMO_LIMIT", "load_answer", "once_per_pass", "settle_answer"]
