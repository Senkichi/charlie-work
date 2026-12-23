from __future__ import annotations

import time
from pathlib import Path

DEFAULT_TIMEOUT_S = 10.0
_POLL_INTERVAL_S = 0.05


def read_worker_marker(
    path: Path,
    *,
    expected: str | None = None,
    reason: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> str:
    deadline = time.monotonic() + timeout
    last: str | None = None

    while time.monotonic() < deadline:
        try:
            last = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            last = None
        except OSError:
            last = None
        else:
            if expected is None:
                if last != "":
                    return last
            elif last == expected:
                return last

        time.sleep(_POLL_INTERVAL_S)

    why = f"\n  invariant: {reason}" if reason else ""
    if last is None:
        raise AssertionError(
            f"worker never created {path} within {timeout}s "
            f"(parent dir exists: {path.parent.exists()}){why}"
        )
    if expected is None:
        raise AssertionError(f"worker left {path} empty after {timeout}s{why}")
    raise AssertionError(
        f"worker did not write the expected marker to {path} within {timeout}s:\n"
        f"  expected: {expected!r}\n"
        f"  observed: {last!r}{why}"
    )
