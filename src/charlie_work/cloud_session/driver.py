from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from ..subprocess_runner import no_console_window_kwargs
from .billing import BILLING_ENV, subscription_env  # noqa: F401  (BILLING_ENV re-exported)

FIRE_URL = "https://api.anthropic.com/v1/claude_code/routines/{trigger_id}/fire"
FIRE_HEADERS = {
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "experimental-cc-routine-2026-04-01",
    "Content-Type": "application/json",
}

PostJson = Callable[[str, Mapping[str, str], bytes, float], tuple[int | None, str]]


@dataclass(frozen=True)
class CloudStart:
    ok: bool
    session_id: str = ""
    url: str = ""
    output: str = ""
    returncode: int | None = None


class CloudDriver(Protocol):
    name: str

    def start(
        self, description: str, *, cwd: Path, session_name: str, env: Mapping[str, str]
    ) -> CloudStart: ...

    def send(self, session_id: str, text: str, *, cwd: Path, env: Mapping[str, str]) -> bool: ...


def post_json(
    url: str, headers: Mapping[str, str], body: bytes, timeout: float
) -> tuple[int | None, str]:
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _field(text: str, key: str) -> str:
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, str) else ""


class ClaudeCloudRoutine:
    name = "claude-cloud"

    def __init__(
        self,
        trigger_id: str,
        token_env: str,
        command: tuple[str, ...] = ("claude",),
        *,
        token: str = "",
        timeout_seconds: int = 180,
        run: Callable[..., Any] = subprocess.run,
        post: PostJson = post_json,
    ) -> None:
        self._trigger_id = trigger_id
        self._token_env = token_env
        self._token = token
        self._command = command
        self._timeout = timeout_seconds
        self._run = run
        self._post = post

    def start(
        self, description: str, *, cwd: Path, session_name: str, env: Mapping[str, str]
    ) -> CloudStart:
        token = self._token
        if not self._trigger_id or not token:
            missing = (
                "trigger id" if not self._trigger_id else f"token variable {self._token_env!r}"
            )
            return CloudStart(ok=False, output=f"cloud task {missing} is not set")
        status, text = self._post(
            FIRE_URL.format(trigger_id=self._trigger_id),
            {**FIRE_HEADERS, "Authorization": f"Bearer {token}"},
            json.dumps({"text": description}).encode("utf-8"),
            float(self._timeout),
        )
        session_id = _field(text, "claude_code_session_id") if status == 200 else ""
        return CloudStart(
            ok=bool(session_id),
            session_id=session_id,
            url=_field(text, "claude_code_session_url") if session_id else "",
            output=text,
            returncode=status,
        )

    def send(self, session_id: str, text: str, *, cwd: Path, env: Mapping[str, str]) -> bool:
        argv = [*self._command, "-p", text, "--cloud", session_id, "--output-format", "json"]
        try:
            proc = self._run(
                argv,
                cwd=cwd,
                env=subscription_env(env),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=self._timeout,
                check=False,
                **no_console_window_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return proc.returncode == 0
