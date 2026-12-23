from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from charlie_work import process_utils as _process_utils
from charlie_work.ledger_context import ledger_env
from charlie_work.process_utils import (
    CpuPriority,
    popen_worker,
)
from . import launch_events
from .adapter_launch import (
    CheckoutFailed,
    CheckoutPlan,
    ReviewCheckout,
    SidecarWriteFailed,
    SpawnedWorker,
    WorkerCheckout,
    complete_launch,
    prepare_checkout,
    spawn_ops_for,
    teardown_checkout,
)
from .atomic_write import write_json_atomic
from .config import (
    CLAUDE_CODE_PROMPT_FILENAME,
    ClaudeCodeConfig,
    OrchestratorConfig,
    ReviewerRoleConfig,
    _DEFAULT_CLAUDE_MODEL,
)
from .env_sanitize import build_worker_env, resolve_pytest_cap, resolve_uv_no_sync, sanitize_env
from .failure_classifier import log_is_stream_json, signature_match_text
from .state import _canonical_started_at, utc_now
from .subprocess_runner import RunResult, resolve_cli_binary, run_captured
from .tee_launch import TeeLaunchError, launch_tee

from .tool_scope import _apply_tool_scope  # noqa: F401
from .throttle_signatures import (
    PERMISSION_DENIED_FAILURE_KIND,
    is_headless_permission_denial,
    is_provider_auth_failure,
    match_quota_tail,
    match_throttle_tail,
)
from .attempt_resume import apply_resume_notice
from .worktree import apply_rework_conflict_notice

PROMPT_FILENAME = CLAUDE_CODE_PROMPT_FILENAME

logger = logging.getLogger(__name__)


def worker_permission_denied(sessions_dir: Path, issue_number: int, detail: str = "") -> bool:
    if is_headless_permission_denial(detail):
        return True
    try:
        payload = json.loads(
            _sidecar_path(sessions_dir, issue_number, "claude-code").read_text(encoding="utf-8")
        )
        log_text = Path(str(payload.get("log_path") or "")).read_text(
            encoding="utf-8", errors="replace"
        )
    except (OSError, ValueError, AttributeError):
        return False
    tail = log_text[-2048:] if len(log_text) > 2048 else log_text
    return is_headless_permission_denial(
        signature_match_text(
            tail,
            cut=len(log_text) > len(tail),
            stream_json=log_is_stream_json(log_text),
            permission=True,
        )
    )


_WORKER_COMMAND_TEMPLATE: tuple[str, ...] = (
    "claude",
    "-p",
    "--permission-mode",
    "bypassPermissions",
)
PROMPTING_PERMISSION_MODES: frozenset[str] = frozenset({"acceptEdits", "default", "plan"})
_REVIEW_COMMAND_TEMPLATE: tuple[str, ...] = ("claude", "-p", "--permission-mode", "plan")


@dataclass(frozen=True)
class ClaudeWorkerRecord:
    issue_number: int
    branch: str
    worktree_path: str
    prompt_path: str
    command: tuple[str, ...]
    pid: int | None
    started_at: str
    log_path: str
    error: str | None = None
    failure_kind: str | None = None
    process_start_time: float | None = None
    reclaimed: str | None = None
    last_activity_at: str | None = None
    log_bytes: int | None = None
    attempt_ref: str | None = None
    attempt_ahead_of_main: int | None = None
    rate_limit_defer_until: str | None = None
    inconclusive_probe_deferred_count: int = 0
    session_id: str | None = None
    adapter_kind: str = "claude-code"
    provider: str = ""
    xdist_cap: str | None = None
    uv_no_sync: str | None = None
    tool_released_at: str | None = None

    def __post_init__(self) -> None:
        canonical = _canonical_started_at(self.started_at, self.process_start_time)
        if canonical != self.started_at:
            object.__setattr__(self, "started_at", canonical)

    @property
    def ok(self) -> bool:
        return self.error is None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["command"] = list(self.command)
        return payload

    @staticmethod
    def from_dict(payload: dict[str, Any]) -> ClaudeWorkerRecord:
        command = payload.get("command") or []
        return ClaudeWorkerRecord(
            issue_number=int(payload["issue_number"]),
            branch=str(payload.get("branch", "")),
            worktree_path=str(payload.get("worktree_path", "")),
            prompt_path=str(payload.get("prompt_path", "")),
            command=tuple(str(part) for part in command),
            pid=int(payload["pid"]) if payload.get("pid") is not None else None,
            started_at=str(payload.get("started_at", "")),
            log_path=str(payload.get("log_path", "")),
            error=payload.get("error"),
            failure_kind=payload.get("failure_kind"),
            process_start_time=payload.get("process_start_time"),
            reclaimed=payload.get("reclaimed"),
            last_activity_at=payload.get("last_activity_at"),
            log_bytes=payload.get("log_bytes"),
            attempt_ref=payload.get("attempt_ref"),
            attempt_ahead_of_main=payload.get("attempt_ahead_of_main"),
            rate_limit_defer_until=payload.get("rate_limit_defer_until"),
            inconclusive_probe_deferred_count=int(
                payload.get("inconclusive_probe_deferred_count") or 0
            ),
            session_id=payload.get("session_id"),
            adapter_kind=str(payload.get("adapter_kind", "claude-code")),
            provider=str(payload.get("provider", "")),
            xdist_cap=payload.get("xdist_cap"),
            uv_no_sync=payload.get("uv_no_sync"),
            tool_released_at=payload.get("tool_released_at"),
        )


_ADAPTER_SIDECAR_SUFFIXES: dict[str, str] = {
    "claude-code": "claude",
    "api": "api",
    "opencode": "opencode",
    "claude-cloud": "cloud",
}

CLAUDE_RECORD_KINDS: frozenset[str] = frozenset(_ADAPTER_SIDECAR_SUFFIXES)


def _sidecar_suffix(adapter_kind: str) -> str:
    try:
        return _ADAPTER_SIDECAR_SUFFIXES[adapter_kind]
    except KeyError as exc:
        raise ValueError(f"unknown adapter_kind {adapter_kind!r}") from exc


def _sidecar_path(
    sessions_dir: Path, issue_number: int, adapter_kind: str = "claude-code"
) -> Path:
    return sessions_dir / f"issue-{issue_number}.{_sidecar_suffix(adapter_kind)}.json"


def _log_path(
    sessions_dir: Path, issue_number: int, *, rework: bool = False, review: bool = False
) -> Path:
    if review:
        suffix = "-review.claude.log"
    elif rework:
        suffix = "-rework.claude.log"
    else:
        suffix = ".claude.log"
    return sessions_dir / f"issue-{issue_number}{suffix}"


def _rotate_old_log(log_path: Path) -> None:
    if not log_path.exists():
        return
    rotated = log_path.with_suffix(log_path.suffix + ".1")
    try:
        if rotated.exists():
            rotated.unlink(missing_ok=True)
        log_path.rename(rotated)
    except OSError:
        pass


def _events_path(
    sessions_dir: Path, issue_number: int, *, rework: bool = False, review: bool = False
) -> Path:
    if review:
        suffix = "-review.events.jsonl"
    elif rework:
        suffix = "-rework.events.jsonl"
    else:
        suffix = ".events.jsonl"
    return sessions_dir / f"issue-{issue_number}{suffix}"


def iter_stream_json_events(text: str) -> Iterator[dict[str, Any]]:
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict):
            yield event


def extract_event_text(event: dict[str, Any]) -> str:
    event_type = event.get("type")

    if event_type == "assistant":
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
        return ""

    if event_type == "result":
        result = event.get("result")
        return result if isinstance(result, str) else ""

    if event_type == "assistant_message":
        content = event.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "".join(
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
        if isinstance(content, dict):
            return str(content.get("text", ""))

    return ""


@dataclass(frozen=True)
class ClaudeProgress:
    tool_call_count: int = 0
    turn_count: int = 0
    tokens: int | None = None
    cost_usd: float | None = None


def iter_claude_events(events_path: Path) -> Iterator[dict[str, Any]]:
    if not events_path.exists():
        return
    try:
        with events_path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, dict):
                    yield event
    except OSError:
        return


def parse_claude_events(events_path: Path) -> ClaudeProgress | None:
    tool_call_count = 0
    turn_count = 0
    tokens = None
    cost_usd = None

    for event in iter_claude_events(events_path):
        event_type = event.get("type")

        if event_type == "assistant":
            turn_count += 1
            message = event.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                tool_call_count += sum(
                    1
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "tool_use"
                )
            usage = message.get("usage") if isinstance(message, dict) else None
            if isinstance(usage, dict):
                per_request = sum(
                    v
                    for v in (
                        usage.get("input_tokens"),
                        usage.get("output_tokens"),
                    )
                    if isinstance(v, int)
                )
                if per_request:
                    tokens = (tokens or 0) + per_request
        elif event_type == "result":
            num_turns = event.get("num_turns")
            if isinstance(num_turns, int) and num_turns > 0:
                turn_count = max(turn_count, num_turns)
            total_cost = event.get("total_cost_usd")
            if isinstance(total_cost, (int, float)):
                cost_usd = float(total_cost)
            usage = event.get("usage")
            if isinstance(usage, dict):
                final_tokens = sum(
                    v
                    for v in (
                        usage.get("input_tokens"),
                        usage.get("output_tokens"),
                    )
                    if isinstance(v, int)
                )
                if final_tokens:
                    tokens = final_tokens

        if event_type == "tool_call":
            tool_call_count += 1
        if event_type in ("user_message", "assistant_message"):
            turn_count += 1
        if "tokens" in event and isinstance(event["tokens"], int):
            tokens = event["tokens"]
        if "cost_usd" in event and isinstance(event["cost_usd"], (int, float)):
            cost_usd = float(event["cost_usd"])

    if tool_call_count == 0 and turn_count == 0 and tokens is None and cost_usd is None:
        return None

    return ClaudeProgress(
        tool_call_count=tool_call_count,
        turn_count=turn_count,
        tokens=tokens,
        cost_usd=cost_usd,
    )


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    write_json_atomic(path, value)


def _write_record(sessions_dir: Path, record: ClaudeWorkerRecord) -> ClaudeWorkerRecord:
    path = _sidecar_path(sessions_dir, record.issue_number, record.adapter_kind)
    if record.error is None:
        _write_json_atomic(path, record.to_dict())
    else:
        launch_events.write_launch_sidecar(_write_json_atomic, path, record.to_dict())
    return record


def _error_record(
    *,
    issue_number: int,
    branch: str,
    worktree_path: str,
    prompt_path: str,
    command: tuple[str, ...],
    log_path: str,
    error: str,
    failure_kind: str | None = None,
    pid: int | None = None,
    process_start_time: float | None = None,
    inconclusive_probe_deferred_count: int = 0,
    session_id: str | None = None,
    adapter_kind: str = "claude-code",
    provider: str = "",
    state_path: Path | None = None,
    role: str = "worker",
    model: str = "",
    error_class: str = launch_events.LAUNCH_ERR_INTERNAL,
) -> ClaudeWorkerRecord:
    record = ClaudeWorkerRecord(
        issue_number=issue_number,
        branch=branch,
        worktree_path=worktree_path,
        prompt_path=prompt_path,
        command=command,
        pid=pid,
        started_at=utc_now(),
        log_path=log_path,
        error=error,
        failure_kind=failure_kind,
        process_start_time=process_start_time,
        inconclusive_probe_deferred_count=inconclusive_probe_deferred_count,
        session_id=session_id,
        adapter_kind=adapter_kind,
        provider=provider,
    )
    launch_events.emit_launch_failed(
        state_path,
        role=role,
        harness=adapter_kind,
        model=model,
        issue_number=None if role == "reviewer" else issue_number,
        pr_number=issue_number if role == "reviewer" else None,
        error_class=error_class,
        error=error,
        failure_kind=failure_kind,
    )
    return record


def _sanitize_review_command_template(
    command_template: tuple[str, ...] | None,
) -> tuple[str, ...]:
    if command_template is None:
        return _REVIEW_COMMAND_TEMPLATE
    filtered: list[str] = []
    skip_next = False
    for token in command_template:
        if skip_next:
            skip_next = False
            continue
        if token == "--permission-mode":
            skip_next = True
            continue
        if token.startswith("--permission-mode="):
            continue
        filtered.append(token)
    return tuple(filtered) + ("--permission-mode", "plan")


def _apply_model_pin(command_template: tuple[str, ...], model: str) -> tuple[str, ...]:
    filtered: list[str] = []
    skip_next = False
    for token in command_template:
        if skip_next:
            skip_next = False
            continue
        if token == "--model":
            skip_next = True
            continue
        if token.startswith("--model="):
            continue
        filtered.append(token)
    return tuple(filtered) + ("--model", model)


def _apply_effort_pin(command_template: tuple[str, ...], effort: str) -> tuple[str, ...]:
    if not effort:
        return command_template
    filtered: list[str] = []
    skip_next = False
    for token in command_template:
        if skip_next:
            skip_next = False
            continue
        if token == "--effort":
            skip_next = True
            continue
        if token.startswith("--effort="):
            continue
        filtered.append(token)
    return tuple(filtered) + ("--effort", effort)


def _review_effort_arm(pr_number: int, fraction: float, salt: str) -> bool:
    digest = hashlib.sha256(f"{salt}:{pr_number}".encode()).digest()
    point = int.from_bytes(digest[:8], "big") / 2**64
    return point < fraction


def resolve_review_effort(
    pr_number: int,
    reviewer: ReviewerRoleConfig,
    claude_code: ClaudeCodeConfig,
) -> tuple[str, str | None]:
    fraction = reviewer.effort_experiment_fraction
    if fraction <= 0.0:
        return (reviewer.effort or claude_code.effort, None)
    if _review_effort_arm(pr_number, fraction, reviewer.effort_experiment_salt):
        return (reviewer.effort, "treatment")
    return (claude_code.effort, "control")


def _apply_max_turns_pin(command_template: tuple[str, ...], max_turns: int) -> tuple[str, ...]:
    if max_turns <= 0:
        return command_template
    filtered: list[str] = []
    skip_next = False
    for token in command_template:
        if skip_next:
            skip_next = False
            continue
        if token == "--max-turns":
            skip_next = True
            continue
        if token.startswith("--max-turns="):
            continue
        filtered.append(token)
    return tuple(filtered) + ("--max-turns", str(max_turns))


def run_quota_probe(*, repo_root: Path, config: OrchestratorConfig) -> bool:
    probe = config.quota_probe
    command = _apply_model_pin(_REVIEW_COMMAND_TEMPLATE, probe.model)
    command = _apply_max_turns_pin(command, 1)
    command = _apply_tool_scope(
        command, config.claude_code.reviewer_tools, config.claude_code.isolate_mcp
    )
    command = (*command, "--setting-sources", "")
    command = (resolve_cli_binary(command[0]), *command[1:])
    result = run_captured(
        list(command),
        cwd=repo_root,
        timeout_seconds=probe.timeout_seconds,
        stdin=probe.prompt,
    )
    combined = f"{result.stdout}\n{result.stderr}"
    tail = combined[-2048:] if len(combined) > 2048 else combined
    if is_provider_auth_failure(tail):
        return False
    if match_quota_tail(tail, config.runtime.quota_error_markers):
        return False
    matched, _reset_minutes = match_throttle_tail(tail, config.runtime.throttle_error_markers)
    if matched:
        return False
    return result.ok


def _render_command(
    command_template: tuple[str, ...],
    prompt_path: Path,
    *,
    issue_number: int,
    branch: str,
) -> tuple[str, ...]:
    values = {
        "prompt_path": str(prompt_path),
        "issue_number": str(issue_number),
        "branch": branch,
    }
    return tuple(
        part if part.startswith('{"mcpServers"') else part.format(**values)
        for part in command_template
    )


def launch_claude_worker(
    issue_number: int,
    branch: str,
    prompt_text: str,
    *,
    repo_root: Path,
    sessions_dir: Path,
    worktrees_dir: Path | None = None,
    venv_source: Path | None = None,
    command_template: tuple[str, ...] | None = None,
    env: dict[str, str] | None = None,
    materialize_dirs: tuple[str, ...] = (),
    rework: bool = False,
    review: bool = False,
    head_sha: str | None = None,
    review_checkouts: Path | None = None,
    legacy_review_checkouts: Path | None = None,
    recovery: dict[str, Any] | None = None,
    base_ref: str = "",
    tee_stream_json: bool = False,
    config: OrchestratorConfig | None = None,
    adapter_kind: str = "claude-code",
    provider: str = "",
    resolved_review_effort: str | None = None,
    model_override: str | None = None,
    max_turns_override: int | None = None,
    cli_pins: Callable[[tuple[str, ...]], tuple[str, ...]] | None = None,
    env_filter: Callable[[dict[str, str]], dict[str, str]] | None = None,
) -> ClaudeWorkerRecord:
    sessions_dir.mkdir(parents=True, exist_ok=True)
    log_path = _log_path(sessions_dir, issue_number, rework=rework, review=review)
    _rotate_old_log(log_path)
    _events_path_old = _events_path(sessions_dir, issue_number, rework=rework, review=review)
    _rotate_old_log(_events_path_old)
    session_id = str(uuid.uuid4())

    if review and adapter_kind != "opencode":
        command_template = _sanitize_review_command_template(command_template)
    elif command_template is None:
        command_template = _WORKER_COMMAND_TEMPLATE
    resolved_config = config or OrchestratorConfig()
    pinned_model = (
        model_override if model_override is not None else resolved_config.worker.model
    ) or _DEFAULT_CLAUDE_MODEL
    launch_state_path = launch_events.state_path_for(repo_root, resolved_config)
    launch_role = "reviewer" if review else "worker"
    if cli_pins is not None:
        command_template = cli_pins(command_template)
    else:
        command_template = _apply_model_pin(command_template, pinned_model)
    if review:
        effort = (
            resolved_review_effort
            if resolved_review_effort is not None
            else resolve_review_effort(
                issue_number, resolved_config.reviewer, resolved_config.claude_code
            )[0]
        )
    else:
        effort = resolved_config.claude_code.effort
    if cli_pins is None:
        command_template = _apply_effort_pin(command_template, effort)
        _claude_code_cfg = resolved_config.claude_code
        command_template = _apply_tool_scope(
            command_template,
            _claude_code_cfg.reviewer_tools if review else _claude_code_cfg.worker_tools,
            _claude_code_cfg.isolate_mcp,
        )
    if review and adapter_kind != "opencode":
        _review_max_turns = (
            max_turns_override
            if max_turns_override is not None
            else resolved_config.review_dispatch.review_max_turns
        )
        command_template = _apply_max_turns_pin(command_template, _review_max_turns)

    ops = spawn_ops_for(adapter_kind, sessions_dir, issue_number)
    prepared = prepare_checkout(
        CheckoutPlan(
            repo_root=repo_root,
            number=issue_number,
            sessions_dir=sessions_dir,
            spec=ReviewCheckout(head_sha or "", review_checkouts, legacy_review_checkouts)
            if review
            else WorkerCheckout(
                branch,
                worktrees_dir,
                venv_source,
                materialize_dirs,
                rework,
                recovery,
                base_ref,
                config,
                prior_sidecar=_sidecar_path(sessions_dir, issue_number, adapter_kind)
                if recovery is not None
                else None,
            ),
        ),
    )
    if isinstance(prepared, CheckoutFailed):
        record = _error_record(
            issue_number=issue_number,
            branch=branch,
            prompt_path="",
            command=command_template,
            log_path=str(log_path),
            session_id=session_id,
            adapter_kind=adapter_kind,
            provider=provider,
            state_path=launch_state_path,
            role=launch_role,
            model=pinned_model,
            error_class=launch_events.LAUNCH_ERR_WORKTREE,
            **asdict(prepared),
        )
        return _write_record(sessions_dir, record)
    worktree = prepared.worktree

    if worktree.rework_conflict is not None:
        prompt_text = apply_rework_conflict_notice(prompt_text, worktree.rework_conflict)

    if worktree.resumed_attempt is not None:
        prompt_text = apply_resume_notice(prompt_text, worktree.resumed_attempt)

    prompt_path = worktree.path / PROMPT_FILENAME
    try:
        prompt_path.write_text(prompt_text, encoding="utf-8")
    except OSError as exc:
        teardown_checkout(prepared)
        record = _error_record(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree.path),
            prompt_path=str(prompt_path),
            command=command_template,
            log_path=str(log_path),
            error=f"failed to write prompt file: {exc}",
            adapter_kind=adapter_kind,
            provider=provider,
            state_path=launch_state_path,
            role=launch_role,
            model=pinned_model,
            error_class=launch_events.LAUNCH_ERR_PROMPT,
        )
        return _write_record(sessions_dir, record)

    try:
        command = _render_command(
            command_template, prompt_path, issue_number=issue_number, branch=branch
        )
    except (KeyError, IndexError, ValueError) as exc:
        teardown_checkout(prepared)
        record = _error_record(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree.path),
            prompt_path=str(prompt_path),
            command=command_template,
            log_path=str(log_path),
            error=f"command template rendering failed: {exc}",
            adapter_kind=adapter_kind,
            provider=provider,
            state_path=launch_state_path,
            role=launch_role,
            model=pinned_model,
            error_class=launch_events.LAUNCH_ERR_RENDER,
        )
        return _write_record(sessions_dir, record)

    if command:
        command = (resolve_cli_binary(command[0]), *command[1:])

    events_path = None
    if tee_stream_json and cli_pins is None:
        command = command + ("--output-format", "stream-json")
        if "--verbose" not in command:
            command = command + ("--verbose",)
        events_path = _events_path(sessions_dir, issue_number, rework=rework, review=review)

    feed_stdin = "{prompt_path}" not in "".join(command_template)
    try:
        sanitized_env = sanitize_env(worktree.path, config=config)
    except OSError as exc:
        teardown_checkout(prepared)
        record = _error_record(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree.path),
            prompt_path=str(prompt_path),
            command=command_template,
            log_path=str(log_path),
            error=f"failed to prepare worker environment: {exc}",
            adapter_kind=adapter_kind,
            provider=provider,
            state_path=launch_state_path,
            role=launch_role,
            model=pinned_model,
            error_class=launch_events.LAUNCH_ERR_ENV,
        )
        return _write_record(sessions_dir, record)
    worker_env = build_worker_env(
        sanitized_env, {**ledger_env("worker", issue_number), **(env or {})}
    )
    if env_filter is not None:
        worker_env = env_filter(worker_env)
    xdist_cap, xdist_cap_source = resolve_pytest_cap(sanitized_env, env)
    uv_no_sync, uv_no_sync_source = resolve_uv_no_sync(worktree.path, sanitized_env, env)

    def _spawn_failed(error: str, error_class: str) -> ClaudeWorkerRecord:
        teardown_checkout(prepared)
        record = _error_record(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree.path),
            prompt_path=str(prompt_path),
            command=command,
            log_path=str(log_path),
            error=error,
            adapter_kind=adapter_kind,
            provider=provider,
            state_path=launch_state_path,
            role=launch_role,
            model=pinned_model,
            error_class=error_class,
        )
        return _write_record(sessions_dir, record)

    try:
        if tee_stream_json and events_path:
            tee_result = launch_tee(
                command=command,
                cwd=str(worktree.path),
                prompt_path=prompt_path,
                feed_stdin=feed_stdin,
                log_path=log_path,
                events_path=events_path,
                worker_env=worker_env,
            )
            if isinstance(tee_result, TeeLaunchError):
                return _spawn_failed(tee_result.error, launch_events.LAUNCH_ERR_SPAWN)
            process = tee_result.process
        else:
            with log_path.open("w", encoding="utf-8", errors="replace") as log_handle:
                if feed_stdin:
                    with prompt_path.open("r", encoding="utf-8") as prompt_handle:
                        process = popen_worker(
                            command,
                            priority=CpuPriority.BELOW_NORMAL,
                            cwd=str(worktree.path),
                            stdin=prompt_handle,
                            stdout=log_handle,
                            stderr=subprocess.STDOUT,
                            env=worker_env,
                            start_new_session=(os.name != "nt"),
                        )
                else:
                    process = popen_worker(
                        command,
                        priority=CpuPriority.BELOW_NORMAL,
                        cwd=str(worktree.path),
                        stdin=subprocess.DEVNULL,
                        stdout=log_handle,
                        stderr=subprocess.STDOUT,
                        env=worker_env,
                        start_new_session=(os.name != "nt"),
                    )
    except OSError as exc:
        return _spawn_failed(f"failed to launch claude: {exc}", launch_events.LAUNCH_ERR_SPAWN)

    def announce(spawned: SpawnedWorker) -> None:
        logger.info(
            "worker launch: adapter=%s issue=%s worktree=%s pid=%s session_id=%s "
            "xdist_cap=%s(%s) uv_no_sync=%s(%s) at=%s",
            adapter_kind,
            issue_number,
            worktree.path,
            spawned.pid,
            session_id,
            xdist_cap,
            xdist_cap_source,
            uv_no_sync,
            uv_no_sync_source,
            datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        )

    def record_for(spawned: SpawnedWorker) -> ClaudeWorkerRecord:
        snapshot = worktree.attempt_snapshot
        return ClaudeWorkerRecord(
            issue_number=issue_number,
            branch=branch,
            worktree_path=str(worktree.path),
            prompt_path=str(prompt_path),
            command=command,
            pid=spawned.pid,
            started_at=utc_now(),
            log_path=str(log_path),
            error=None,
            process_start_time=spawned.process_start_time,
            reclaimed=worktree.reclaimed,
            attempt_ref=snapshot.ref_name if snapshot else None,
            attempt_ahead_of_main=snapshot.ahead_of_main_count if snapshot else None,
            session_id=session_id,
            adapter_kind=adapter_kind,
            provider=provider,
            xdist_cap=xdist_cap,
            uv_no_sync=uv_no_sync,
        )

    result = complete_launch(
        process,
        checkout_path=worktree.path,
        session_id=session_id,
        outcome_worktree=None if review else worktree.path,
        record_for=record_for,
        ops=ops,
        announce=announce,
    )
    if isinstance(result, SidecarWriteFailed):
        return _spawn_failed(result.error, launch_events.LAUNCH_ERR_INTERNAL)
    return result


def read_worker_records(
    sessions_dir: Path, *, adapter_kind: str | None = "claude-code"
) -> list[ClaudeWorkerRecord]:
    if not sessions_dir.is_dir():
        return []
    if adapter_kind is None:
        suffixes = list(_ADAPTER_SIDECAR_SUFFIXES.values())
    else:
        suffixes = [_sidecar_suffix(adapter_kind)]
    records: list[ClaudeWorkerRecord] = []
    paths = sorted(
        path for suffix in suffixes for path in sessions_dir.glob(f"issue-*.{suffix}.json")
    )
    for path in paths:
        try:
            with path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        try:
            records.append(ClaudeWorkerRecord.from_dict(data))
        except (KeyError, TypeError, ValueError):
            continue
    return records


def probe_claude(
    repo_root: Path, *, command: tuple[str, ...] = ("claude", "--version")
) -> RunResult:
    resolved_command = (resolve_cli_binary(command[0]), *command[1:]) if command else command
    return run_captured(list(resolved_command), cwd=repo_root, timeout_seconds=15)


def _get_process_start_time(pid: int) -> float | None:
    return _process_utils.get_process_start_time(pid)


__all__ = [
    "PROMPT_FILENAME",
    "ClaudeWorkerRecord",
    "launch_claude_worker",
    "read_worker_records",
    "probe_claude",
    "PERMISSION_DENIED_FAILURE_KIND",
    "PROMPTING_PERMISSION_MODES",
    "is_headless_permission_denial",
    "worker_permission_denied",
    "_sidecar_path",
    "ClaudeProgress",
    "parse_claude_events",
    "iter_claude_events",
    "_events_path",
]
