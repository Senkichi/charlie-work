from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .subprocess_runner import no_console_window_kwargs


@dataclass(frozen=True)
class NotifyResult:
    ok: bool
    error: str | None = None


@dataclass(frozen=True)
class AttentionEntry:
    issue_number: int
    adapter_kind: str
    health: str
    previous_health: str | None
    last_log_line: str | None
    pid: int | None
    terminal_tool: str | None = None
    terminal_reason: str | None = None


@dataclass(frozen=True)
class AttentionDigest:
    generated_at: str
    repo: str
    transitions: tuple[AttentionEntry, ...]


def reviewer_quota_alert_digest(
    generated_at: str, repo: str, quota: Mapping[str, Any]
) -> AttentionDigest:
    return AttentionDigest(
        generated_at=generated_at,
        repo=repo,
        transitions=(
            AttentionEntry(
                issue_number=0,
                adapter_kind="reviewer",
                health="REVIEWER_QUOTA_EXHAUSTED",
                previous_health=None,
                last_log_line=(
                    f"throttled_until={quota.get('throttled_until')} "
                    f"probe_after={quota.get('probe_after')}"
                ),
                pid=None,
                terminal_tool=None,
                terminal_reason="all reviewer launches deferred until the quota probe succeeds",
            ),
        ),
    )


def harness_auth_alert_digest(
    generated_at: str,
    harness: str,
    *,
    evidence: str,
    affected: Mapping[str, Any],
    next_probe_at: str,
) -> AttentionDigest:
    affected_text = "; ".join(
        f"{repo}: {', '.join(f'#{n}' for n in issues)}"
        for repo, issues in sorted(affected.items())
    )
    return AttentionDigest(
        generated_at=generated_at,
        repo="fleet",
        transitions=(
            AttentionEntry(
                issue_number=0,
                adapter_kind=harness,
                health="HARNESS_AUTH_BLOCKED",
                previous_health=None,
                last_log_line=evidence or None,
                pid=None,
                terminal_tool=None,
                terminal_reason=(
                    f"launches on {harness} are blocked fleet-wide; next probe {next_probe_at}"
                    + (f"; affected {affected_text}" if affected_text else "")
                ),
            ),
        ),
    )


@dataclass(frozen=True)
class DigestFileStatus:
    exists: bool
    age_seconds: float | None


def digest_file_status(config: Any, *, now: float | None = None) -> DigestFileStatus | None:
    if str(getattr(config, "sink", "") or "").lower() != "file":
        return None
    file_path = getattr(config, "file_path", "")
    if not file_path:
        return None
    try:
        mtime = Path(file_path).stat().st_mtime
    except OSError:
        return DigestFileStatus(exists=False, age_seconds=None)
    current = time.time() if now is None else now
    return DigestFileStatus(exists=True, age_seconds=current - mtime)


def _webhook_sink(config: Any, digest: AttentionDigest) -> NotifyResult:
    if not config.webhook_url:
        return NotifyResult(ok=False, error="webhook_url is empty")

    try:
        payload = json.dumps(
            {
                "generated_at": digest.generated_at,
                "repo": digest.repo,
                "transitions": [
                    {
                        "issue_number": e.issue_number,
                        "adapter_kind": e.adapter_kind,
                        "health": e.health,
                        "previous_health": e.previous_health,
                        "last_log_line": e.last_log_line,
                        "pid": e.pid,
                        "terminal_tool": e.terminal_tool,
                        "terminal_reason": e.terminal_reason,
                    }
                    for e in digest.transitions
                ],
            }
        ).encode("utf-8")

        request = urllib.request.Request(
            config.webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        with urllib.request.urlopen(request, timeout=10) as response:
            if 200 <= response.status < 300:
                return NotifyResult(ok=True)
            else:
                return NotifyResult(ok=False, error=f"webhook returned status {response.status}")
    except urllib.error.URLError as e:
        return NotifyResult(ok=False, error=f"webhook URL error: {e}")
    except (OSError, TimeoutError) as e:
        return NotifyResult(ok=False, error=f"webhook request failed: {e}")
    except Exception as e:
        return NotifyResult(ok=False, error=f"webhook unexpected error: {e}")


_DESKTOP_SEVERITIES = frozenset(
    {
        "STALLED",
        "RUNAWAY",
        "DEAD",
        "ERROR",
        "HARNESS_AUTH_BLOCKED",
        "OPERATOR_QUEUE_IMPACT",
        "PARKED_ROOT_STALL",
        "OUTBOUND_BODY_SECRET_REFUSED",
    }
)
_MAX_DESKTOP_REASON_LENGTH = 80


def _truncate_desktop_reason(text: str | None) -> str | None:
    if not text:
        return text
    if len(text) <= _MAX_DESKTOP_REASON_LENGTH:
        return text
    return text[: _MAX_DESKTOP_REASON_LENGTH - 3] + "..."


def _desktop_context_line(entry: AttentionEntry) -> str:
    if entry.issue_number > 0:
        return f"Issue #{entry.issue_number}"
    return entry.adapter_kind or "fleet"


def _desktop_message(digest: AttentionDigest) -> tuple[str, str] | None:
    filtered = tuple(e for e in digest.transitions if e.health in _DESKTOP_SEVERITIES)
    if not filtered:
        return None

    if len(filtered) == 1:
        entry = filtered[0]
        context = _desktop_context_line(entry)
        message = f"{context}: {entry.health}"
        if entry.previous_health is not None:
            message += f" (was {entry.previous_health})"

        reason_parts: list[str] = []
        if entry.terminal_reason:
            reason_parts.append(entry.terminal_reason)
        last_line = _truncate_desktop_reason(entry.last_log_line)
        if last_line and last_line != entry.terminal_reason:
            reason_parts.append(last_line)
        if reason_parts:
            message += " — " + " — ".join(reason_parts)
    else:
        contexts = [
            str(e.issue_number) if e.issue_number > 0 else (e.adapter_kind or "fleet")
            for e in filtered
        ]
        message = f"{len(filtered)} issues need attention: {', '.join(contexts)}"

    return f"charlie-work: {digest.repo}", message


def _ps_single_quote(value: str) -> str:
    value = value.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return value.replace("'", "''")


def _send_desktop_toast(title: str, message: str) -> NotifyResult:
    if os.name == "nt":
        try:
            ps_command = f"""
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]
[void][Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]
[void][Windows.UI.Notifications.ToastTemplateType, Windows.UI.Notifications, ContentType=WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, ContentType=WindowsRuntime]

$template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$textNodes = $template.GetElementsByTagName('text')
$textNodes.Item(0).InnerText = '{_ps_single_quote(title)}'
$textNodes.Item(1).InnerText = '{_ps_single_quote(message)}'
$toast = [Windows.UI.Notifications.ToastNotification]::new($template)
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('charlie-work')
$notifier.Show($toast)
"""
            result = subprocess.run(
                ["powershell", "-Command", ps_command],
                capture_output=True,
                text=True,
                timeout=10,
                **no_console_window_kwargs(),
            )
            if result.returncode == 0:
                return NotifyResult(ok=True)
        except (subprocess.SubprocessError, TimeoutError, OSError):
            pass

        try:
            result = subprocess.run(
                ["msg", "*", title + " - " + message],
                capture_output=True,
                text=True,
                timeout=5,
                **no_console_window_kwargs(),
            )
            return NotifyResult(ok=True)
        except (subprocess.SubprocessError, TimeoutError, OSError) as e:
            return NotifyResult(ok=False, error=f"msg.exe failed: {e}")
    else:
        try:
            result = subprocess.run(
                ["notify-send", title, message],
                capture_output=True,
                text=True,
                timeout=5,
                **no_console_window_kwargs(),
            )
            if result.returncode == 0:
                return NotifyResult(ok=True)
            else:
                return NotifyResult(
                    ok=False, error=f"notify-send failed with exit code {result.returncode}"
                )
        except (subprocess.SubprocessError, TimeoutError, OSError) as e:
            return NotifyResult(ok=False, error=f"notify-send not found or failed: {e}")

    return NotifyResult(ok=False, error="desktop notification failed")


def _desktop_sink(config: Any, digest: AttentionDigest) -> NotifyResult:
    rendered = _desktop_message(digest)
    if rendered is None:
        return NotifyResult(ok=True, error="no desktop-severity transitions")
    title, message = rendered
    return _send_desktop_toast(title, message)


def _shell_sink(config: Any, digest: AttentionDigest) -> NotifyResult:
    if not config.shell_command:
        return NotifyResult(ok=False, error="shell_command is empty")

    try:
        digest_json = json.dumps(
            {
                "generated_at": digest.generated_at,
                "repo": digest.repo,
                "transitions": [
                    {
                        "issue_number": e.issue_number,
                        "adapter_kind": e.adapter_kind,
                        "health": e.health,
                        "previous_health": e.previous_health,
                        "last_log_line": e.last_log_line,
                        "pid": e.pid,
                        "terminal_tool": e.terminal_tool,
                        "terminal_reason": e.terminal_reason,
                    }
                    for e in digest.transitions
                ],
            }
        )

        command = config.shell_command + (digest_json,)
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            **no_console_window_kwargs(),
        )

        if result.returncode == 0:
            return NotifyResult(ok=True)
        else:
            return NotifyResult(
                ok=False,
                error=f"shell command exited with code {result.returncode}: {result.stderr[:200] if result.stderr else ''}",
            )
    except (subprocess.SubprocessError, TimeoutError, OSError) as e:
        return NotifyResult(ok=False, error=f"shell command failed: {e}")
    except Exception as e:
        return NotifyResult(ok=False, error=f"shell unexpected error: {e}")


def _file_sink(config: Any, digest: AttentionDigest) -> NotifyResult:
    if not config.file_path:
        return NotifyResult(ok=False, error="file_path is empty")

    try:
        file_path = Path(config.file_path)
        file_path.parent.mkdir(parents=True, exist_ok=True)

        digest_dict = {
            "generated_at": digest.generated_at,
            "repo": digest.repo,
            "transitions": [
                {
                    "issue_number": e.issue_number,
                    "adapter_kind": e.adapter_kind,
                    "health": e.health,
                    "previous_health": e.previous_health,
                    "last_log_line": e.last_log_line,
                    "pid": e.pid,
                    "terminal_tool": e.terminal_tool,
                    "terminal_reason": e.terminal_reason,
                }
                for e in digest.transitions
            ],
        }

        with file_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(digest_dict) + "\n")

        return NotifyResult(ok=True)
    except (OSError, IOError) as e:
        return NotifyResult(ok=False, error=f"file write failed: {e}")
    except Exception as e:
        return NotifyResult(ok=False, error=f"file unexpected error: {e}")


def emit_digest(config: Any, digest: AttentionDigest) -> NotifyResult:
    if not config.enabled:
        return NotifyResult(ok=True, error="notify disabled")

    sink = config.sink.lower()

    if sink == "webhook":
        return _webhook_sink(config, digest)
    elif sink == "desktop":
        return _desktop_sink(config, digest)
    elif sink == "shell":
        return _shell_sink(config, digest)
    elif sink == "file":
        return _file_sink(config, digest)
    else:
        return NotifyResult(ok=False, error=f"unknown sink: {sink}")


@dataclass(frozen=True)
class NotifyMessage:
    title: str
    body: str
    command: str | None = None


def _message_fields(message: NotifyMessage) -> dict[str, Any]:
    return {"title": message.title, "body": message.body, "command": message.command}


def _webhook_message_sink(config: Any, message: NotifyMessage) -> NotifyResult:
    if not config.webhook_url:
        return NotifyResult(ok=False, error="webhook_url is empty")

    try:
        payload = json.dumps(_message_fields(message)).encode("utf-8")
        request = urllib.request.Request(
            config.webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            if 200 <= response.status < 300:
                return NotifyResult(ok=True)
            else:
                return NotifyResult(ok=False, error=f"webhook returned status {response.status}")
    except urllib.error.URLError as e:
        return NotifyResult(ok=False, error=f"webhook URL error: {e}")
    except (OSError, TimeoutError) as e:
        return NotifyResult(ok=False, error=f"webhook request failed: {e}")
    except Exception as e:
        return NotifyResult(ok=False, error=f"webhook unexpected error: {e}")


def _desktop_message_sink(config: Any, message: NotifyMessage) -> NotifyResult:
    body = message.body
    if message.command:
        body = f"{body}\n{message.command}" if body else message.command
    return _send_desktop_toast(f"charlie-work: {message.title}", body)


def _shell_message_sink(config: Any, message: NotifyMessage) -> NotifyResult:
    if not config.shell_command:
        return NotifyResult(ok=False, error="shell_command is empty")

    try:
        command = config.shell_command + (json.dumps(_message_fields(message)),)
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            **no_console_window_kwargs(),
        )
        if result.returncode == 0:
            return NotifyResult(ok=True)
        else:
            return NotifyResult(
                ok=False,
                error=f"shell command exited with code {result.returncode}: {result.stderr[:200] if result.stderr else ''}",
            )
    except (subprocess.SubprocessError, TimeoutError, OSError) as e:
        return NotifyResult(ok=False, error=f"shell command failed: {e}")
    except Exception as e:
        return NotifyResult(ok=False, error=f"shell unexpected error: {e}")


def _file_message_sink(config: Any, message: NotifyMessage) -> NotifyResult:
    if not config.file_path:
        return NotifyResult(ok=False, error="file_path is empty")

    try:
        file_path = Path(config.file_path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        with file_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_message_fields(message)) + "\n")
        return NotifyResult(ok=True)
    except (OSError, IOError) as e:
        return NotifyResult(ok=False, error=f"file write failed: {e}")
    except Exception as e:
        return NotifyResult(ok=False, error=f"file unexpected error: {e}")


def emit_message(config: Any, message: NotifyMessage) -> NotifyResult:
    if not config.enabled:
        return NotifyResult(ok=True, error="notify disabled")

    sink = config.sink.lower()

    if sink == "webhook":
        return _webhook_message_sink(config, message)
    elif sink == "desktop":
        return _desktop_message_sink(config, message)
    elif sink == "shell":
        return _shell_message_sink(config, message)
    elif sink == "file":
        return _file_message_sink(config, message)
    else:
        return NotifyResult(ok=False, error=f"unknown sink: {sink}")
