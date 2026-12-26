from __future__ import annotations

import subprocess
import types
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

from charlie_work import subprocess_runner

_POPEN_ONLY_KWARGS = frozenset({"stdin", "stdout", "stderr", "start_new_session"})


class _RunBackedProcess:
    def __init__(self, fake_run: Callable[..., Any], command: Any, kwargs: dict[str, Any]) -> None:
        self._fake_run = fake_run
        self._command = command
        self._kwargs = {k: v for k, v in kwargs.items() if k not in _POPEN_ONLY_KWARGS}
        self._ran = False
        self.pid = -1
        self.returncode: int | None = None
        self.stdin = self.stdout = self.stderr = None

    def communicate(
        self, input: str | None = None, timeout: float | None = None
    ) -> tuple[Any, Any]:
        if self._ran:
            return "", ""
        self._ran = True
        completed = self._fake_run(
            self._command,
            capture_output=True,
            timeout=timeout,
            check=False,
            input=input,
            **self._kwargs,
        )
        self.returncode = completed.returncode
        return completed.stdout, completed.stderr

    def kill(self) -> None:
        return None


def _proxy_subprocess(fake_run: Callable[..., Any]) -> types.SimpleNamespace:
    proxy = types.SimpleNamespace(**vars(subprocess))
    proxy.Popen = lambda command, **kwargs: _RunBackedProcess(fake_run, command, kwargs)
    return proxy


def patch_run_captured(fake_run: Callable[..., Any]) -> Any:
    return patch.object(subprocess_runner, "subprocess", _proxy_subprocess(fake_run))


def monkeypatch_run_captured(monkeypatch: Any, fake_run: Callable[..., Any]) -> None:
    monkeypatch.setattr(subprocess_runner, "subprocess", _proxy_subprocess(fake_run))
