from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from enum import Enum
from typing import Any

from .subprocess_runner import hidden_console_kwargs


class CpuPriority(Enum):
    NORMAL = "normal"
    BELOW_NORMAL = "below_normal"


_PRIORITY_CREATIONFLAGS: dict[CpuPriority, int] = {
    CpuPriority.NORMAL: getattr(subprocess, "NORMAL_PRIORITY_CLASS", 0),
    CpuPriority.BELOW_NORMAL: getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0),
}


def popen_worker(
    args: Sequence[str] | str,
    *,
    priority: CpuPriority,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    **popen_kwargs: Any,
) -> subprocess.Popen[Any]:
    if cwd is not None:
        popen_kwargs["cwd"] = cwd
    if env is not None:
        popen_kwargs["env"] = env

    if "start_new_session" not in popen_kwargs and os.name != "nt":
        popen_kwargs["start_new_session"] = True

    extra_flags = popen_kwargs.pop("creationflags", 0) | _PRIORITY_CREATIONFLAGS[priority]
    process_group_flag = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    popen_kwargs.update(hidden_console_kwargs(extra_flags | process_group_flag))

    return subprocess.Popen(args, **popen_kwargs)
