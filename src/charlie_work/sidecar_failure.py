"""Shared reap-time Sidecar failure writer.

When a dead Worker or Reviewer is reaped, this module reads its Sidecar,
classifies the death from the log tail, writes ``failure_kind`` back, and
notes a restricting death in the Quota ledger. It runs at reap time rather
than launch time, so it lives beside ``adapter_fate_profile.py`` rather than
in ``adapter_launch/``.

Log-tail classification runs before the caller's fallback: a provider
throttle or authentication failure carries its own cooldown and must win over
a generic ``stalled`` fallback, while an unrecognized tail uses the fallback.
Completion is ground truth rather than a heuristic (issue #656): a Terminal
record proving this pid exited 0 with a worker outcome means the log tail is
completion prose, so it is not searched for failure signatures. Harness-auth
classification (issue #2810) is additionally withheld when its kill switch is
off or when the Terminal record cannot show a non-zero exit for this pid.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from .config import OrchestratorConfig
from .process_utils import terminal_record_for_pid, terminal_record_proves_completion
from .throttle_signatures import HARNESS_AUTH_FAILED_KIND


def record_sidecar_failure(
    view_kind: str,
    sessions_dir: Path,
    number: int,
    *,
    fallback_kind: str | None = None,
    config: OrchestratorConfig | None = None,
    session_completed: bool = False,
    now: datetime | None = None,
) -> tuple[str | None, str | None]:
    """Classify one dead session and write its Sidecar's ``failure_kind``.

    Returns ``(failure_kind, throttled_until_iso)``. The first element is
    ``None`` when the Sidecar is absent, unreadable, not a mapping, the harness
    has no Sidecar, or no classification or fallback resolves; the second is only
    non-``None`` when log-tail classification matched a throttle signature.
    """
    from . import adapter_fate_profile

    profile = adapter_fate_profile.profile_for(view_kind)
    if profile is None:
        raise ValueError(f"unknown adapter_kind {view_kind!r}")
    if profile.sidecar is None:
        return None, None
    access = profile.sidecar

    sidecar_path = access.path(sessions_dir, number)
    if not sidecar_path.exists():
        return None, None

    try:
        with sidecar_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None, None

    if not isinstance(payload, dict):
        return None, None

    if payload.get("failure_kind") is not None:
        return payload["failure_kind"], None

    completed = session_completed or terminal_record_proves_completion(
        sessions_dir, number, access.terminal_suffix, payload.get("pid")
    )
    classified_kind: str | None = None
    throttled_until: str | None = None
    log_path_str = payload.get("log_path") if not completed else None
    if log_path_str:
        if config is not None:
            throttle_markers = config.runtime.throttle_error_markers
            quota_markers = config.runtime.quota_error_markers
            resume_margin_seconds = config.runtime.throttle_resume_margin_s
        else:
            throttle_markers = None
            quota_markers = None
            resume_margin_seconds = 0

        gate_kwargs: dict[str, bool] = {}
        if profile.harness_auth_evidence is not None and not _harness_auth_allowed(
            sessions_dir, number, access.terminal_suffix, payload.get("pid"), config
        ):
            gate_kwargs = {"harness_auth": False}

        from . import worker_fate

        classified_kind, throttled_until = worker_fate.classify_for(
            view_kind,
            Path(log_path_str),
            throttle_markers,
            quota_error_markers=quota_markers,
            resume_margin_seconds=resume_margin_seconds,
            now=now,
            **gate_kwargs,
        )

    resolved_kind = classified_kind or fallback_kind
    if resolved_kind is None:
        return None, None

    payload["failure_kind"] = resolved_kind
    access.write(sidecar_path, payload)

    hook_kwargs: dict[str, str | None] = {}
    if (
        profile.harness_auth_evidence is not None
        and resolved_kind == HARNESS_AUTH_FAILED_KIND
        and log_path_str
    ):
        from . import harness_auth_block

        hook_kwargs = harness_auth_block.death_hook_fields(
            view_kind, Path(log_path_str), payload, sessions_dir
        )

    from . import role_quota_ledger

    role_quota_ledger.record_classified_death(
        payload,
        resolved_kind,
        throttled_until,
        source=access.failure_source,
        **hook_kwargs,
    )
    return resolved_kind, throttled_until


def _harness_auth_allowed(
    sessions_dir: Path,
    number: int,
    terminal_suffix: str,
    pid: object,
    config: OrchestratorConfig | None,
) -> bool:
    """Whether ``harness_auth_failed`` may be classified for this exited session.

    False when the kill switch is off, or when a terminal record for ``pid``
    exists without a non-zero ``exit_code`` (exit 0, or an unknown exit, cannot
    vouch for "the CLI failed to authenticate").
    """
    if config is not None and not config.fleet.harness_auth_block_enabled:
        return False
    terminal = terminal_record_for_pid(sessions_dir, number, terminal_suffix, pid)
    if terminal is None:
        return True
    exit_code = terminal.get("exit_code")
    return isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0
