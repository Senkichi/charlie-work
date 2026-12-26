from __future__ import annotations

from typing import Protocol


class ProcessProbe(Protocol):
    def is_alive(self, pid: int | None, start_time: float | None = None) -> bool: ...

    def start_time(self, pid: int) -> float | None: ...


class RealProcessProbe:
    def is_alive(self, pid: int | None, start_time: float | None = None) -> bool:
        if pid is None or pid <= 0:
            return False
        from .. import process_utils as pu

        return pu.is_pid_alive(pid, start_time)

    def start_time(self, pid: int) -> float | None:
        from .. import process_utils as pu

        return pu.get_process_start_time(pid)
