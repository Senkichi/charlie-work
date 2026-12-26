from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Mapping

from charlie_work import markdown_fence
from charlie_work.attachment_contracts import baseline_dir
from charlie_work.attachment_contracts.baseline import TamperError
from charlie_work.attachment_contracts.check import check_file
from charlie_work.attachment_contracts.model import AdvisoryRecord, Finding

_ADVISORY_LOG_REL = Path(".var/attachment-contracts/advisories.jsonl")
_ACTIONABLE_SEVERITIES = frozenset({"block", "error"})

ADVISORY_COMMENT_MARKER = "<!-- attachment-advisories v1 -->"


def _advisory_record_from_raw(raw: object) -> AdvisoryRecord | None:
    if not isinstance(raw, dict):
        return None
    try:
        severity = str(raw["severity"])
        file_ = str(raw["file"])
        identity = str(raw["identity"])
        message = str(raw["message"])
    except KeyError:
        return None
    redirect_raw = raw.get("redirect")
    redirect = str(redirect_raw) if isinstance(redirect_raw, str) else None
    timestamp_raw = raw.get("timestamp")
    timestamp = str(timestamp_raw) if isinstance(timestamp_raw, str) else None
    return AdvisoryRecord(
        severity=severity,  # type: ignore[arg-type]
        file=file_,
        identity=identity,
        message=message,
        redirect=redirect,
        timestamp=timestamp,
    )


def _find_baseline_root(target: Path) -> Path | None:
    start = target if target.is_dir() else target.parent
    current = start.resolve()
    while True:
        if baseline_dir.find_baseline(current) is not None:
            return current
        parent = current.parent
        if parent == current:
            return None
        current = parent


def _is_unattended(env: Mapping[str, str]) -> bool:
    return env.get("CHARLIE_FLEET_WORKER") == "1" or env.get("CLAUDE_CODE_UNATTENDED") == "1"


def _resolve_mode(root: Path, env: Mapping[str, str]) -> str:
    override = env.get("ATTACHMENT_CONTRACTS_MODE")
    if override:
        return override
    baseline_path = baseline_dir.find_baseline(root)
    if baseline_path is None:
        return "advise"
    try:
        document = baseline_dir.load(baseline_path)
    except (TamperError, OSError, ValueError):
        return "advise"
    mode = document.get("mode", "advise")
    return mode if isinstance(mode, str) and mode else "advise"


def _format_message(findings: list[Finding]) -> str:
    lines = ["Attachment-Point Contracts:"]
    for f in findings:
        line = f"[{f.severity}] {f.identity} ({f.file}): {f.message}"
        if f.redirect:
            line += f" -> redirect: {f.redirect}"
        lines.append(line)
    return "\n".join(lines)


def _append_advisory_log(root: Path, findings: list[Finding]) -> None:
    log_path = root / _ADVISORY_LOG_REL
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            for f in findings:
                fh.write(
                    json.dumps(
                        {
                            "severity": f.severity,
                            "file": f.file,
                            "identity": f.identity,
                            "message": f.message,
                            "redirect": f.redirect,
                            "timestamp": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    + "\n"
                )
    except OSError:
        pass


def advisory_log_exists(root: Path) -> bool:
    return (root / _ADVISORY_LOG_REL).is_file()


def read_advisories(root: Path) -> tuple[AdvisoryRecord, ...]:
    log_path = root / _ADVISORY_LOG_REL
    try:
        lines = log_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ()

    records: list[AdvisoryRecord] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        record = _advisory_record_from_raw(raw)
        if record is not None:
            records.append(record)
    return tuple(records)


def parse_advisories_comment(body: str) -> tuple[AdvisoryRecord, ...] | None:
    if not isinstance(body, str) or not body.lstrip().startswith(ADVISORY_COMMENT_MARKER):
        return None

    decoded = None
    for structure in (markdown_fence.scan(body), markdown_fence.scan(body, max_indent=None)):
        lines = markdown_fence.split_lines(body)
        for fence in structure.fences:
            content_end = fence.end - 1 if fence.closed else fence.end
            payload_text = "\n".join(lines[fence.start + 1 : content_end]).strip()
            if not payload_text:
                continue
            try:
                candidate = json.loads(payload_text)
            except json.JSONDecodeError:
                continue
            if isinstance(candidate, list):
                decoded = candidate
                break
        if decoded is not None:
            break
    if decoded is None:
        return ()
    records: list[AdvisoryRecord] = []
    for element in decoded:
        record = _advisory_record_from_raw(element)
        if record is not None:
            records.append(record)
    return tuple(records)


def _extract_file_path(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    file_path = tool_input.get("file_path")
    return file_path if isinstance(file_path, str) and file_path else None


def _apply_string_edit(content: str, old: str, new: str, replace_all: bool) -> str:
    if replace_all:
        return content.replace(old, new)
    index = content.find(old)
    if index == -1:
        return content
    return content[:index] + new + content[index + len(old) :]


def _compute_proposed_content(
    tool_name: object, tool_input: object, current_text: str | None
) -> str | None:
    if not isinstance(tool_input, dict):
        return None
    if tool_name == "Write":
        content = tool_input.get("content")
        return content if isinstance(content, str) else None
    if current_text is None:
        return None
    if tool_name == "Edit":
        old = tool_input.get("old_string")
        new = tool_input.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            return None
        return _apply_string_edit(current_text, old, new, bool(tool_input.get("replace_all")))
    if tool_name == "MultiEdit":
        edits = tool_input.get("edits")
        if not isinstance(edits, list):
            return None
        text = current_text
        for edit in edits:
            if not isinstance(edit, dict):
                return None
            old = edit.get("old_string")
            new = edit.get("new_string")
            if not isinstance(old, str) or not isinstance(new, str):
                return None
            text = _apply_string_edit(text, old, new, bool(edit.get("replace_all")))
        return text
    return None


def main(
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    err_stream = stderr if stderr is not None else sys.stderr
    environ = env if env is not None else os.environ

    try:
        payload = json.load(in_stream)
    except (json.JSONDecodeError, ValueError):
        return 0

    file_path = _extract_file_path(payload)
    if file_path is None:
        return 0

    target = Path(file_path)
    root = _find_baseline_root(target)
    if root is None:
        return 0

    try:
        rel_path = target.resolve().relative_to(root).as_posix()
    except ValueError:
        return 0

    current_text: str | None
    try:
        current_text = (root / rel_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        current_text = None

    proposed_text = _compute_proposed_content(
        payload.get("tool_name") if isinstance(payload, dict) else None,
        payload.get("tool_input") if isinstance(payload, dict) else None,
        current_text,
    )
    content_overrides = {rel_path: proposed_text} if proposed_text is not None else None

    try:
        findings = check_file(rel_path, root, content_overrides=content_overrides)
    except Exception:
        return 0
    actionable = [f for f in findings if f.severity in _ACTIONABLE_SEVERITIES]
    if not actionable:
        return 0

    unattended = _is_unattended(environ)
    mode = _resolve_mode(root, environ)
    message = _format_message(actionable)

    if unattended or mode != "enforce":
        out_stream.write(json.dumps({"hookSpecificOutput": {"additionalContext": message}}) + "\n")
        _append_advisory_log(root, actionable)
        return 0

    err_stream.write(message + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
