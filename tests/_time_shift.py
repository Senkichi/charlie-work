from __future__ import annotations

from datetime import datetime, timedelta, tzinfo


def shifted_datetime(seconds: float) -> type[datetime]:
    offset = timedelta(seconds=seconds)

    class _Shifted(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return datetime.now(tz) + offset

    return _Shifted
