from __future__ import annotations

import subprocess
import sys
from typing import Any, TypedDict

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)


class _SpawnKwargs(TypedDict, total=False):
    creationflags: int
    startupinfo: Any


def no_console_window_kwargs(extra_creationflags: int = 0) -> _SpawnKwargs:
    if sys.platform != "win32" or not _CREATE_NO_WINDOW:
        return {}
    if extra_creationflags & _DETACHED_PROCESS:
        return {"creationflags": extra_creationflags}
    return {"creationflags": extra_creationflags | _CREATE_NO_WINDOW}
