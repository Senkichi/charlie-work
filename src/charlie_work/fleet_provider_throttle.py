from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from . import host as _host
from .layout import fleet_dir
from .state import advisory_file_lock, save_state
from .command_result import CommandResult

logger = logging.getLogger(__name__)

FLEET_SCOPED_THROTTLE_REASONS: frozenset[str] = frozenset({"rate_limited", "quota_exhausted"})

RESUME_SURVIVAL_SECONDS = 300

RESUME_PROBE_FILENAME = "provider_resume_probe.json"

_DEFAULT_ADAPTER_KIND = "claude-code"


ResumeAction = Literal["open", "defer_throttled", "defer_probe", "admit_one"]


@dataclass(frozen=True)
class ResumeDecision:
    action: ResumeAction
    throttled_until: datetime | None = None
    probe_survived: bool = False
    adapter_kind: str | None = None
    harness_auth: bool = False
    probe_keys: tuple[str, ...] = ()

    @property
    def deferred(self) -> bool:
        return self.action in ("defer_throttled", "defer_probe")

    @property
    def deferred_reason(self) -> str | None:
        if self.action == "defer_throttled":
            from .role_selection import REASON_HARNESS_AUTH_BLOCKED

            return REASON_HARNESS_AUTH_BLOCKED if self.harness_auth else "provider_throttled_fleet"
        if self.action == "defer_probe":
            return "provider_resume_staggered"
        return None

    def deferral_data(self) -> dict[str, Any]:
        return {
            "deferred_reason": self.deferred_reason,
            "throttled_until": self.throttled_until.isoformat() if self.throttled_until else None,
        }

    def deferred_result(self, what: str, data: dict[str, Any]) -> CommandResult:
        return CommandResult(
            False,
            f"{what} deferred: fleet provider throttle ({self.action})",
            {**data, **self.deferral_data()},
        )

    def cap_limit(self, limit: int) -> int:
        return min(limit, 1) if self.action == "admit_one" else limit


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def latest_fleet_throttle(
    state_files: Iterable[Path], adapter_kind: str, *, selection: Any = None
) -> datetime | None:
    from . import role_selection

    latest: datetime | None = None
    for path in state_files:
        data = _read_json(path)
        reason = data.get("throttle_reason")
        if reason not in FLEET_SCOPED_THROTTLE_REASONS:
            continue
        window_adapter = data.get("throttle_adapter_kind") or _DEFAULT_ADAPTER_KIND
        if window_adapter != adapter_kind:
            continue
        until = _parse_iso(data.get("throttled_until"))
        if until is None:
            continue
        if selection is not None and role_selection.window_covered(
            data.get("throttled_until"),
            selection,
            reason=reason,
            adapter_kind=window_adapter,
            harness=data.get("throttle_harness"),
            model=data.get("throttle_model"),
        ):
            continue
        if latest is None or until > latest:
            latest = until
    return latest


def resume_probe_path(fleet_dir_override: str | None = None) -> Path:
    return fleet_dir(override=fleet_dir_override) / RESUME_PROBE_FILENAME


def decide_launch(
    state_files: Iterable[Path],
    adapter_kind: str,
    *,
    selection: Any = None,
    fleet_dir_override: str | None = None,
    now: datetime | None = None,
) -> ResumeDecision:
    latest = latest_fleet_throttle(state_files, adapter_kind, selection=selection)
    if latest is None:
        return ResumeDecision("open")
    return decide_probe_gate(latest, adapter_kind, fleet_dir_override=fleet_dir_override, now=now)


def decide_probe_gate(
    latest: datetime,
    probe_key: str,
    *,
    fleet_dir_override: str | None = None,
    now: datetime | None = None,
) -> ResumeDecision:
    resolved_now = now if now is not None else datetime.now(UTC)
    if latest > resolved_now:
        return ResumeDecision("defer_throttled", throttled_until=latest)
    probe = _read_json(resume_probe_path(fleet_dir_override)).get(probe_key)
    if not isinstance(probe, dict):
        return ResumeDecision("admit_one", throttled_until=latest)
    probe_at = _parse_iso(probe.get("launched_at"))
    if probe_at is None or probe_at < latest:
        return ResumeDecision("admit_one", throttled_until=latest)
    survived_at = _parse_iso(probe.get("survived_at"))
    if survived_at is not None and survived_at >= latest:
        return ResumeDecision("open", throttled_until=latest)
    if not _any_probe_alive(probe.get("probes")):
        return ResumeDecision("admit_one", throttled_until=latest)
    if resolved_now - probe_at < timedelta(seconds=RESUME_SURVIVAL_SECONDS):
        return ResumeDecision("defer_probe", throttled_until=latest)
    return ResumeDecision("open", throttled_until=latest, probe_survived=True)


def _any_probe_alive(probes: Any) -> bool:
    if not isinstance(probes, list):
        return False
    for entry in probes:
        if not isinstance(entry, dict) or not isinstance(entry.get("pid"), int):
            continue
        start = entry.get("process_start_time")
        if _host.current().probe.is_alive(
            entry["pid"], start if isinstance(start, (int, float)) else None
        ):
            return True
    return False


def _write_probe_entry(
    adapter_kind: str, fleet_dir_override: str | None, entry: dict[str, Any]
) -> None:
    path = resume_probe_path(fleet_dir_override)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with advisory_file_lock(path):
            data = _read_json(path)
            data[adapter_kind] = entry
            # write-gate-exempt(issue=1993): module-level helper, no write_gate receiver.
            save_state(path, data)
    except (OSError, RuntimeError) as exc:
        logger.warning("could not record resume probe for %s: %s", adapter_kind, exc)


def note_probe_launch(
    adapter_kind: str,
    probes: Sequence[tuple[int, float | None]],
    *,
    fleet_dir_override: str | None = None,
    now: datetime | None = None,
) -> None:
    resolved_now = now if now is not None else datetime.now(UTC)
    _write_probe_entry(
        adapter_kind,
        fleet_dir_override,
        {
            "launched_at": _iso(resolved_now),
            "probes": [{"pid": pid, "process_start_time": start} for pid, start in probes],
        },
    )


def note_probe_survived(
    adapter_kind: str,
    *,
    fleet_dir_override: str | None = None,
    now: datetime | None = None,
) -> None:
    resolved_now = now if now is not None else datetime.now(UTC)
    entry = _read_json(resume_probe_path(fleet_dir_override)).get(adapter_kind)
    if isinstance(entry, dict):
        _write_probe_entry(
            adapter_kind, fleet_dir_override, {**entry, "survived_at": _iso(resolved_now)}
        )


def note_probe_from_results(app: Any, resume: ResumeDecision, results: Iterable[Any]) -> None:
    if resume.action != "admit_one":
        return
    probes = [(r.pid, r.process_start_time) for r in results if r.ok and r.pid is not None]
    if probes:
        for key in (
            resume.adapter_kind or worker_adapter_kind(app.config.worker.harness),
            *resume.probe_keys,
        ):
            note_probe_launch(key, probes, fleet_dir_override=app.fleet_dir_override)


def worker_adapter_kind(harness: str) -> str:
    from .harnesses import HARNESS_REGISTRY

    cap = HARNESS_REGISTRY.get(harness)
    return cap.adapter_kind if cap is not None else harness


def decide_for_app(
    app: Any, *, selection: Any = None, now: datetime | None = None
) -> ResumeDecision:
    from .fleet_registry import registered_state_dirs
    from .layout import state_file_path

    override = app.fleet_dir_override
    state_files = [
        app.paths.state_file,
        *(state_file_path(d) for d in registered_state_dirs(override)),
    ]
    adapter_kind = None
    if selection is not None:
        from .role_selection import selection_adapter_kind

        adapter_kind = selection_adapter_kind(selection)
    if adapter_kind is None:
        adapter_kind = worker_adapter_kind(app.config.worker.harness)
    decision = replace(
        decide_launch(
            state_files,
            adapter_kind,
            selection=selection,
            fleet_dir_override=override,
            now=now,
        ),
        adapter_kind=adapter_kind,
    )
    if decision.probe_survived:
        note_probe_survived(adapter_kind, fleet_dir_override=override, now=now)
    return _with_harness_auth_gate(app, decision, selection=selection, now=now)


_ACTION_SEVERITY: dict[str, int] = {
    "open": 0,
    "admit_one": 1,
    "defer_probe": 2,
    "defer_throttled": 3,
}


def _with_harness_auth_gate(
    app: Any, decision: ResumeDecision, *, selection: Any, now: datetime | None
) -> ResumeDecision:
    from . import harness_auth_block

    config = app.config
    if not config.fleet.harness_auth_block_enabled:
        return decision
    entry = getattr(selection, "entry", None)
    harness = entry.harness if entry is not None else config.worker.harness
    auth = harness_auth_block.decide_for_harness(
        harness, fleet_dir_override=app.fleet_dir_override, now=now
    )
    if auth is None:
        return decision
    outranks = _ACTION_SEVERITY[auth.action] - _ACTION_SEVERITY[decision.action]
    if outranks > 0 or (outranks == 0 and auth.deferred):
        return replace(
            auth,
            adapter_kind=decision.adapter_kind,
            probe_survived=decision.probe_survived,
        )
    if auth.action == "admit_one":
        return replace(decision, probe_keys=(*decision.probe_keys, *auth.probe_keys))
    return decision
