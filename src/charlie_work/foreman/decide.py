from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import env_sanitize, fleet_paths, host, role_quota_ledger, role_selection, tool_scope
from ..adapter_fate_profile import classify_for
from ..atomic_write import write_text_atomic
from ..claude_code import (
    _REVIEW_COMMAND_TEMPLATE,
    _apply_max_turns_pin,
    _apply_model_pin,
    _sanitize_review_command_template,
)
from ..config import OrchestratorConfig
from ..foreman_config import FOREMAN_DEFAULT_MODEL
from ..harnesses import HARNESS_REGISTRY
from ..role_chain import RoleEntry
from ..role_selection import RoleSelection
from ..subprocess_runner import RunResult, resolve_cli_binary
from ..throttle_signatures import is_provider_throttle_failure
from .paths import tree_path

_DECIDE_LOG_NAME = "decide.log"

_DECIDE_HARNESS = "claude-code"

_DECIDE_ADAPTER_KIND = HARNESS_REGISTRY[_DECIDE_HARNESS].adapter_kind

_DECIDE_ROLE = "foreman"

_DECIDE_PINNED_FLAGS = ("--output-format", "--json-schema", "--setting-sources")


@dataclass(frozen=True)
class DecideForeman:
    root: Path
    config: OrchestratorConfig


@dataclass(frozen=True)
class DecideResult:
    output: dict[str, Any] | None = None
    error: str | None = None
    deferred: bool = False
    failure_kind: str | None = None
    selection: RoleSelection | None = None
    num_turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    duration_seconds: float = 0.0
    permission_denials: int = 0
    first_denied_tool: str | None = None

    @property
    def ok(self) -> bool:
        return self.output is not None and not self.deferred and self.error is None

    @property
    def entry(self) -> RoleEntry | None:
        return self.selection.entry if self.selection is not None else None


def _strip_pinned_flags(command: tuple[str, ...]) -> tuple[str, ...]:
    filtered: list[str] = []
    skip_next = False
    for token in command:
        if skip_next:
            skip_next = False
            continue
        if token in _DECIDE_PINNED_FLAGS:
            skip_next = True
            continue
        if any(token.startswith(f"{flag}=") for flag in _DECIDE_PINNED_FLAGS):
            continue
        filtered.append(token)
    return tuple(filtered)


def _decide_argv(
    config: OrchestratorConfig, entry: RoleEntry, schema_json: str
) -> tuple[str, ...]:
    template = config.claude_code.command or _REVIEW_COMMAND_TEMPLATE
    if isinstance(template, str):
        template = tuple(template.split())
    command = _sanitize_review_command_template(tuple(template))
    command = _apply_model_pin(command, entry.model or FOREMAN_DEFAULT_MODEL)
    command = _apply_max_turns_pin(command, config.foreman.max_model_turns)
    command = tool_scope._apply_tool_scope(
        command, config.foreman.tools, config.claude_code.isolate_mcp
    )
    command = _strip_pinned_flags(command)
    command = (
        *command,
        "--output-format",
        "json",
        "--json-schema",
        schema_json,
        "--setting-sources",
        "",
    )
    return (resolve_cli_binary(command[0]), *command[1:])


def _decide_failure_message(argv: tuple[str, ...], result: RunResult) -> str:
    status = result.error or f"exit {result.returncode}"
    tail = next(
        (line.strip() for line in reversed(result.stderr.splitlines()) if line.strip()),
        "no output",
    )
    return f"{Path(argv[0]).name}: {status}: {tail}"


def _write_decide_log(log_path: Path, argv: tuple[str, ...], result: RunResult) -> None:
    status = (
        f"timed out after the deadline (error: {result.error})"
        if result.timed_out
        else f"returncode={result.returncode} error={result.error!r}"
    )
    write_text_atomic(
        log_path,
        f"$ {' '.join(argv)}\n[{status}]\n=== stderr ===\n{result.stderr}\n"
        f"=== stdout ===\n{result.stdout}",
    )


def _envelope_failure(envelope: Any) -> str | None:
    if not isinstance(envelope, dict):
        return "decide output is not a JSON result envelope"
    if envelope.get("is_error"):
        detail = str(envelope.get("result") or "").strip()
        return f"decide reported is_error (subtype={envelope.get('subtype')!r})" + (
            f": {detail}" if detail else ""
        )
    if not isinstance(envelope.get("structured_output"), dict):
        return f"decide produced no schema-valid output (subtype={envelope.get('subtype')!r})"
    return None


def _launch_cwd(tree: Path) -> Path:
    local = fleet_paths._drive_letter_form(tree)
    if local == tree:
        return tree
    try:
        return local if os.path.samefile(str(local), str(tree)) else tree
    except OSError:
        return tree


def _denied_tools(envelope: Mapping[str, Any]) -> tuple[int, str | None]:
    denials = envelope.get("permission_denials")
    if not isinstance(denials, list) or not denials:
        return 0, None
    name: Any = None
    if isinstance(denials[0], Mapping):
        name = denials[0].get("tool_name") or denials[0].get("name")
    return len(denials), (str(name) if name is not None else None)


def decide(
    foreman: DecideForeman,
    briefing_text: str,
    schema: Mapping[str, Any],
    turn_dir: Path,
) -> DecideResult:
    ports = host.current()
    config = foreman.config
    selection = role_selection.select_for_config(
        config.foreman.chain, config, now=ports.clock.now()
    )

    if selection.entry is None:
        return DecideResult(
            error=f"foreman role chain exhausted: {selection.exhausted_reason}",
            deferred=True,
            selection=selection,
        )
    entry = selection.entry
    if entry.harness != _DECIDE_HARNESS:
        return DecideResult(
            error=(
                f"unsupported foreman harness {entry.harness!r}: "
                "decide supports claude-code only -- a config error, not a launch failure"
            ),
            selection=selection,
        )
    if not isinstance(schema, Mapping):
        return DecideResult(
            error=f"action schema must be a JSON object, got {type(schema).__name__}",
            selection=selection,
        )
    try:
        schema_json = json.dumps({k: v for k, v in schema.items() if k != "$schema"})
    except (TypeError, ValueError) as exc:
        return DecideResult(
            error=f"action schema is not JSON-serializable: {exc}", selection=selection
        )
    try:
        tree = tree_path(foreman.root)
    except ValueError as exc:
        return DecideResult(error=str(exc), selection=selection)
    if not tree.is_dir():
        return DecideResult(
            error=f"foreman tree missing at {tree} -- Collect creates it before Decide",
            selection=selection,
        )

    argv = _decide_argv(config, entry, schema_json)
    try:
        env = env_sanitize.sanitize_env(tree, tmp_dir=turn_dir / "tmp", config=config)
    except OSError as exc:
        return DecideResult(
            error=f"failed to prepare decide environment: {exc}", selection=selection
        )
    env = env_sanitize.build_worker_env(env, None)

    launched = ports.clock.monotonic()
    try:
        result = ports.decide_launch.launch(
            argv,
            cwd=_launch_cwd(tree),
            env=env,
            timeout_seconds=config.foreman.decide_timeout_seconds,
            stdin=briefing_text,
        )
    except Exception as exc:
        result = RunResult(
            returncode=None, stdout="", stderr="", error=f"{type(exc).__name__}: {exc}"
        )
    duration = ports.clock.monotonic() - launched
    log_path = turn_dir / _DECIDE_LOG_NAME
    try:
        _write_decide_log(log_path, argv, result)
    except OSError:
        pass

    error_text: str | None = None
    output: dict[str, Any] | None = None
    num_turns = 0
    input_tokens = 0
    output_tokens = 0
    cost_usd = 0.0
    permission_denials = 0
    first_denied_tool: str | None = None
    if result.ok:
        try:
            envelope: Any = json.loads(result.stdout)
        except json.JSONDecodeError:
            envelope = None
        error_text = _envelope_failure(envelope)
        if error_text is None:
            output = envelope["structured_output"]
            usage = envelope.get("usage")
            if isinstance(usage, Mapping):
                input_tokens = int(usage.get("input_tokens") or 0)
                output_tokens = int(usage.get("output_tokens") or 0)
            num_turns = int(envelope.get("num_turns") or 0)
            cost_usd = float(envelope.get("total_cost_usd") or 0.0)
            permission_denials, first_denied_tool = _denied_tools(envelope)
    else:
        error_text = _decide_failure_message(argv, result)

    if error_text is None:
        return DecideResult(
            output=output,
            selection=selection,
            num_turns=num_turns,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            duration_seconds=duration,
            permission_denials=permission_denials,
            first_denied_tool=first_denied_tool,
        )

    failure_kind, until = classify_for(
        _DECIDE_ADAPTER_KIND,
        log_path,
        config.runtime.throttle_error_markers,
        quota_error_markers=config.runtime.quota_error_markers,
        now=ports.clock.now(),
        harness_auth=role_selection.harness_auth_enabled(config),
    )
    if failure_kind is not None:
        stamp = role_quota_ledger.session_stamp(
            _DECIDE_ROLE, *selection.entry_key, selection.index or 0
        )
        role_quota_ledger.record_classified_death(
            {role_quota_ledger.SESSION_ROLE_KEY: stamp},
            failure_kind,
            until,
            source="foreman_decide",
            harness=entry.harness,
            evidence=error_text[:500],
        )
    return DecideResult(
        error=error_text,
        deferred=is_provider_throttle_failure(failure_kind),
        failure_kind=failure_kind,
        selection=selection,
        duration_seconds=duration,
    )
