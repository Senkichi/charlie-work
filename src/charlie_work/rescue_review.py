from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import markdown_fence, markdown_guard
from .env_sanitize import sanitize_env
from .subprocess_runner import no_console_window_kwargs

if TYPE_CHECKING:
    from .config import OrchestratorConfig

logger = logging.getLogger(__name__)

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

LEGACY_VACUOUS_SUMMARY = "Cross-family review found BLOCKER/MAJOR findings"

_CAVEAT = (
    "> Findings below are **leads, not verdicts** — this cross-family model "
    "over-escalates severity. Verify each against the live code before folding "
    "it in, reject over-escalations with a reason, and never let this report "
    "gate a merge on its own."
)

_TRANSIENT_RE = re.compile(
    r"(?:rate\s+limit|too\s+many\s+requests|temporarily\s+unavailable|"
    r"try\s+again\s+later|reset\s+in\s+.*?minute|please\s+try\s+again)",
    re.IGNORECASE,
)

_BLOCKED_RE = re.compile(
    r"(?:blocked from performing|blocked from completing|"
    r"all tool calls are being rejected|permission denied|please re-run|"
    r"re-run the review|i'm blocked|i am blocked|cannot perform the review|"
    r"unable to perform the review|tool use has been disabled|refused to execute)",
    re.IGNORECASE,
)

_VERDICT_RE = re.compile(
    r"^\s*verdict\s*:|^#+\s*verdict\b|\*\*\s*verdict\s*:?\s*\*\*\s*:?",
    re.IGNORECASE | re.MULTILINE,
)

_SEVERITY_RE = re.compile(
    r"\*\*(?:BLOCKER|MAJOR|MINOR|NIT)\*\*"
    r"|^#+\s*(?:BLOCKER|MAJOR|MINOR|NIT)\b",
    re.MULTILINE,
)

_VERDICT_FENCE_RE = re.compile(r"```(?:[a-zA-Z0-9_+-]*)\s*\n(.*?)```", re.DOTALL)


def _looks_transient(*texts: str) -> bool:
    return bool(_TRANSIENT_RE.search("\n".join(texts)))


def extract_report_body(text: str) -> str:
    text = text.strip()
    if not text.startswith("# Cross-family adversarial review"):
        return text
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "---":
            return "\n".join(lines[i + 1 :]).strip()
    return text


def extract_head_ref_oid(text: str) -> str | None:
    text = text.strip()
    if not text.startswith("# Cross-family adversarial review"):
        return None
    for line in text.splitlines():
        if line.strip().startswith("<!-- PR head SHA:"):
            match = re.search(r"PR head SHA: ([^<\s]+)", line)
            return match.group(1) if match else None
    return None


def report_body_is_valid(body: str) -> bool:
    text = extract_report_body(body)
    if not text:
        return False
    if _BLOCKED_RE.search(text):
        return False
    if _SEVERITY_RE.search(text):
        return True
    if _VERDICT_RE.search(text):
        return True
    return _find_json_verdict(text) is not None


@dataclass(frozen=True)
class CrossFamilyResult:
    ok: bool
    report_path: str
    model: str
    returncode: int | None = None
    error: str | None = None
    reused: bool = False


def render_command(command: Sequence[str] | str, values: dict[str, str]) -> list[str] | str:
    if isinstance(command, str):
        return command.format(**values)
    return [str(part).format(**values) for part in command]


def run_cross_family_review(
    *,
    model: str,
    command: Sequence[str] | str,
    repo_root: Path,
    prompt_text: str,
    prompt_path: Path,
    report_path: Path,
    timeout_seconds: int,
    dry_run: bool = False,
    runner: Runner = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
    head_ref_oid: str | None = None,
    tmp_dir: Path | None = None,
    config: "OrchestratorConfig | None" = None,
) -> CrossFamilyResult:
    if dry_run:
        return CrossFamilyResult(
            ok=False,
            report_path=str(report_path),
            model=model,
            returncode=None,
            error="DRY-RUN: cross-family review not executed",
        )

    if report_path.exists() and report_path.stat().st_size > 0:
        old_text = report_path.read_text(encoding="utf-8")
        old_head_sha = extract_head_ref_oid(old_text)
        if old_head_sha and head_ref_oid and old_head_sha != head_ref_oid:
            old_body = extract_report_body(old_text)
            if report_body_is_valid(old_body):
                logger.warning(
                    f"Cross-family report staleness detected: overwriting report for PR head "
                    f"{old_head_sha[:12]} with new report for PR head {head_ref_oid[:12]}. "
                    f"Previous report may have reviewed stale code."
                )

    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(prompt_text, encoding="utf-8")

    rendered = render_command(command, {"model": model, "prompt_path": str(prompt_path)})
    try:
        env = sanitize_env(repo_root, tmp_dir=tmp_dir, config=config)
    except OSError as exc:
        return _fail(report_path, model, f"failed to prepare review environment: {exc}")

    try:
        stdout = ""
        for attempt in range(2):
            try:
                completed = runner(
                    rendered,
                    cwd=str(repo_root),
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    capture_output=True,
                    timeout=timeout_seconds,
                    shell=isinstance(rendered, str),
                    check=False,
                    env=env,
                    **no_console_window_kwargs(),
                )
            except subprocess.TimeoutExpired as exc:
                partial = (
                    exc.stdout.decode("utf-8", "replace")
                    if isinstance(exc.stdout, bytes)
                    else (exc.stdout or "")
                )
                return _fail(
                    report_path,
                    model,
                    f"cross-family review timed out after {timeout_seconds}s",
                    partial=str(partial),
                )
            except OSError as exc:
                return _fail(report_path, model, f"cross-family runner failed to start: {exc}")
            except subprocess.SubprocessError as exc:
                return _fail(report_path, model, f"cross-family review errored: {exc}")

            stdout = completed.stdout or ""
            if completed.returncode == 0:
                break

            detail = (completed.stderr or "").strip()
            if attempt == 0 and _looks_transient(stdout, detail):
                sleep(90.0)
                continue

            return _fail(
                report_path,
                model,
                f"cross-family runner exited {completed.returncode}"
                + (f": {detail}" if detail else ""),
                partial=stdout,
                returncode=completed.returncode,
            )

        if not report_body_is_valid(stdout):
            return _fail(
                report_path,
                model,
                "cross-family review produced an empty or blocked report",
                partial=stdout,
                returncode=0,
            )

        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(_report(model, stdout, head_ref_oid), encoding="utf-8")
        return CrossFamilyResult(ok=True, report_path=str(report_path), model=model, returncode=0)
    finally:
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _report(model: str, body: str, head_ref_oid: str | None = None) -> str:
    header = f"# Cross-family adversarial review — `{model}`"
    if head_ref_oid:
        header += f"\n\n<!-- PR head SHA: {head_ref_oid} -->"
    return f"{header}\n\n{_CAVEAT}\n\n---\n\n{body.strip()}\n"


def _fail(
    report_path: Path,
    model: str,
    reason: str,
    *,
    partial: str = "",
    returncode: int | None = None,
) -> CrossFamilyResult:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    stub = f"# Cross-family adversarial review — `{model}` (UNAVAILABLE)\n\n> {reason}\n"
    if partial.strip():
        stub += f"\n---\n\nPartial output before failure:\n\n{partial.strip()}\n"
    report_path.write_text(stub, encoding="utf-8")
    return CrossFamilyResult(
        ok=False, report_path=str(report_path), model=model, returncode=returncode, error=reason
    )


@dataclass(frozen=True)
class CrossFamilyVerdict:
    decision: str
    summary: str
    required_changes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            self.decision == "request_changes"
            and not self.required_changes
            and not self.summary.strip()
        ):
            raise ValueError(
                "CrossFamilyVerdict(decision='request_changes') requires "
                "required_changes or a non-empty summary; a verdict with "
                "neither is content-free and cannot be constructed (issue #784)"
            )


def _scan_find_json_verdict(body: str) -> CrossFamilyVerdict | None:
    for fence_body in markdown_fence.fence_bodies_latest_first(body):
        verdict = _parse_json_verdict_body(fence_body)
        if verdict is not None:
            return verdict
    return None


def _find_json_verdict(
    body: str, *, on_disagreement: markdown_guard.DisagreementCallback | None = None
) -> CrossFamilyVerdict | None:
    return markdown_guard.choose_more_severe(
        _legacy_find_json_verdict(body),
        _scan_find_json_verdict(body),
        guard=markdown_guard.GUARD_RESCUE_VERDICT,
        decision_of=lambda verdict: verdict.decision,
        on_disagreement=on_disagreement,
    )


def _legacy_find_json_verdict(body: str) -> CrossFamilyVerdict | None:
    for match in reversed(list(_VERDICT_FENCE_RE.finditer(body))):
        candidate = match.group(1).strip()
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        decision = data.get("decision")
        if decision not in ("approved", "request_changes"):
            continue
        summary = data.get("summary")
        if not isinstance(summary, str):
            continue
        stripped_summary = summary.strip()
        if not stripped_summary:
            continue
        if stripped_summary.startswith("<") and stripped_summary.endswith(">"):
            continue
        raw_changes = data.get("required_changes")
        if raw_changes is None:
            required_changes: tuple[str, ...] = ()
        elif isinstance(raw_changes, list) and all(isinstance(item, str) for item in raw_changes):
            required_changes = tuple(item.strip() for item in raw_changes if item.strip())
        else:
            continue
        return CrossFamilyVerdict(
            decision=decision, summary=stripped_summary, required_changes=required_changes
        )
    return None


def _parse_json_verdict_body(fence_body: str) -> CrossFamilyVerdict | None:
    candidate = fence_body.strip()
    if not candidate:
        return None
    try:
        data = json.loads(candidate)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    decision = data.get("decision")
    if decision not in ("approved", "request_changes"):
        return None
    summary = data.get("summary")
    if not isinstance(summary, str):
        return None
    stripped_summary = summary.strip()
    if not stripped_summary:
        return None
    if stripped_summary.startswith("<") and stripped_summary.endswith(">"):
        return None
    raw_changes = data.get("required_changes")
    if raw_changes is None:
        required_changes: tuple[str, ...] = ()
    elif isinstance(raw_changes, list) and all(isinstance(item, str) for item in raw_changes):
        required_changes = tuple(item.strip() for item in raw_changes if item.strip())
    else:
        return None
    return CrossFamilyVerdict(
        decision=decision, summary=stripped_summary, required_changes=required_changes
    )


__all__ = [
    "CrossFamilyResult",
    "CrossFamilyVerdict",
    "LEGACY_VACUOUS_SUMMARY",
    "render_command",
    "run_cross_family_review",
    "extract_report_body",
    "extract_head_ref_oid",
    "report_body_is_valid",
]
