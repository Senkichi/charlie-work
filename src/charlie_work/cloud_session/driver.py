"""Start a provider cloud session and send it a message. One driver per provider."""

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

# Either variable makes the CLI bill a pay-per-use key instead of the
# subscription login, so no cloud command ever runs with them set.
BILLING_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

FIRE_URL = "https://api.anthropic.com/v1/claude_code/routines/{trigger_id}/fire"
FIRE_HEADERS = {
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "experimental-cc-routine-2026-04-01",
    "Content-Type": "application/json",
}

# (url, headers, body, timeout_seconds) -> (HTTP status or None, response text)
PostJson = Callable[[str, Mapping[str, str], bytes, float], tuple[int | None, str]]


@dataclass(frozen=True)
class CloudStart:
    """What a start call produced. ``ok`` is False when no session was created."""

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


def subscription_env(environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` without the variables that would switch billing to an API key."""
    return {key: value for key, value in environ.items() if key not in BILLING_ENV}


def post_json(
    url: str, headers: Mapping[str, str], body: bytes, timeout: float
) -> tuple[int | None, str]:
    """POST ``body``; return the HTTP status (None when no response came back) and the text."""
    request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _field(text: str, key: str) -> str:
    """``key`` of the JSON object ``text``, or "" when absent or not a string."""
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    value = data.get(key) if isinstance(data, dict) else None
    return value if isinstance(value, str) else ""


class ClaudeCloudRoutine:
    """Claude Code cloud sessions, started by firing the repo's cloud scheduled task.

    The CLI creates a new cloud session only from an interactive terminal, so
    ``start`` fires a per-repo task over HTTPS with that task's own token
    instead. The task holds the repository, model and a fixed prompt that
    tells the session to read the prompt branch named in the fire text; the
    fire text is the only thing that differs between launches. The task and
    its token belong to the operator's subscription: a fire bills the plan,
    never an API key. ``send`` uses the CLI, which messages an existing
    session without a terminal.
    """

    name = "claude-cloud"

    def __init__(
        self,
        trigger_id: str,
        token_env: str,
        command: tuple[str, ...] = ("claude",),
        *,
        timeout_seconds: int = 180,
        run: Callable[..., Any] = subprocess.run,
        post: PostJson = post_json,
    ) -> None:
        self._trigger_id = trigger_id
        self._token_env = token_env
        self._command = command
        self._timeout = timeout_seconds
        self._run = run
        self._post = post

    def start(
        self, description: str, *, cwd: Path, session_name: str, env: Mapping[str, str]
    ) -> CloudStart:
        """Fire the task with ``description`` as its text. ``session_name`` is not used:
        a fired session carries the task's name."""
        token = env.get(self._token_env, "") if self._token_env else ""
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
