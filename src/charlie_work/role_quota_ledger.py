from __future__ import annotations

import json
import logging
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .atomic_write import write_json_atomic
from .file_lock import try_acquire_byte_range_lock
from .fleet_paths import fleet_dir
from .harnesses import HARNESS_REGISTRY
from .iso_timestamp import parse_iso_timestamp
from .throttle_signatures import HARNESS_AUTH_FAILED_KIND

logger = logging.getLogger(__name__)

LEDGER_FILENAME = "role_quota_ledger.json"
LEDGER_LOCK_FILENAME = "role_quota_ledger.lock"
LEDGER_VERSION = 1

SESSION_ROLE_KEY = "role_entry"

RESTRICTING_FAILURE_KINDS = frozenset({"rate_limited", "quota_exhausted", "cloud_unavailable"})

CONSECUTIVE_HIT_RESET_WINDOW = timedelta(hours=2)
MAX_ESCALATED_BACKOFF = timedelta(hours=4)
_ESCALATABLE_BASE_MAX = timedelta(hours=2)

_LOCK_WAIT_SECONDS = 2.0

HARNESS_WIDE_MODEL = "*"
HARNESS_AUTH_REASON = HARNESS_AUTH_FAILED_KIND
HARNESS_AUTH_BASE_WINDOW = timedelta(minutes=15)


def ledger_path() -> Path:
    return fleet_dir() / LEDGER_FILENAME


def _format_z(moment: datetime) -> str:
    aware = moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)
    return aware.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _key(harness: str, model: str) -> str:
    return f"{harness}|{model}"


def _read_raw(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict) or not isinstance(raw.get("restrictions"), dict):
        return {}
    return raw


def _iter_restrictions(*, wide: bool | None) -> dict[tuple[str, str], datetime]:
    result: dict[tuple[str, str], datetime] = {}
    for record in _read_raw(ledger_path()).get("restrictions", {}).values():
        if not isinstance(record, dict):
            continue
        harness, model = record.get("harness"), record.get("model")
        if wide is not None and (model == HARNESS_WIDE_MODEL) != wide:
            continue
        until = parse_iso_timestamp(record.get("until"))
        if isinstance(harness, str) and isinstance(model, str) and until is not None:
            result[(harness, model)] = until
    return result


def load_restrictions(*, harness_auth: bool = True) -> dict[tuple[str, str], datetime]:
    return _iter_restrictions(wide=None if harness_auth else False)


def load_harness_restrictions() -> dict[tuple[str, str], datetime]:
    return _iter_restrictions(wide=True)


def list_harness_blocks() -> list[HarnessBlock]:
    blocks = [
        _parse_block(record)
        for record in _read_raw(ledger_path()).get("restrictions", {}).values()
        if isinstance(record, dict) and record.get("model") == HARNESS_WIDE_MODEL
    ]
    return [block for block in blocks if block is not None]


def effective_restriction(
    ledger: Mapping[tuple[str, str], datetime], harness: str, model: str, now: datetime
) -> tuple[datetime | None, bool]:
    own = ledger.get((harness, model))
    wide = ledger.get((harness, HARNESS_WIDE_MODEL))
    own = own if own is not None and own > now else None
    wide = wide if wide is not None and wide > now else None
    if wide is not None and (own is None or wide >= own):
        return wide, True
    return own, False


def _acquire_lock(path: Path) -> Any:
    deadline = time.monotonic() + _LOCK_WAIT_SECONDS
    lock = try_acquire_byte_range_lock(path)
    while lock is None and time.monotonic() < deadline:
        time.sleep(random.uniform(0.02, 0.08))
        lock = try_acquire_byte_range_lock(path)
    return lock


def record_restriction(
    harness: str,
    model: str,
    until: str | datetime,
    *,
    reason: str | None,
    source: str,
    role: str = "",
    now: datetime | None = None,
) -> bool:
    until_dt = parse_iso_timestamp(until)
    if until_dt is None or not isinstance(harness, str) or not isinstance(model, str):
        return False
    resolved_now = (now if now is not None else datetime.now(UTC)).replace(microsecond=0)
    until_dt = until_dt.replace(microsecond=0)
    path = ledger_path()
    lock = _acquire_lock(path.with_name(LEDGER_LOCK_FILENAME))
    if lock is None:
        logger.warning("role quota ledger lock busy; writing without it")
    try:
        raw = _read_raw(path)
        restrictions = dict(raw.get("restrictions", {}))
        existing = restrictions.get(_key(harness, model))
        existing_until = (
            parse_iso_timestamp(existing.get("until")) if isinstance(existing, dict) else None
        )
        prev_hits = existing.get("consecutive_hits", 1) if isinstance(existing, dict) else 1
        if not (isinstance(prev_hits, int) and prev_hits >= 1):
            prev_hits = 1
        if (
            existing_until is not None
            and existing_until <= resolved_now
            and resolved_now - existing_until <= CONSECUTIVE_HIT_RESET_WINDOW
        ):
            consecutive_hits = prev_hits + 1
            base_duration = until_dt - resolved_now
            if timedelta(0) < base_duration <= _ESCALATABLE_BASE_MAX:
                until_dt = resolved_now + min(
                    base_duration * (2 ** min(consecutive_hits - 1, 3)),
                    MAX_ESCALATED_BACKOFF,
                )
        elif existing_until is not None and existing_until > resolved_now:
            consecutive_hits = prev_hits
        else:
            consecutive_hits = 1
        if existing_until is not None and existing_until >= until_dt:
            return False
        restrictions[_key(harness, model)] = {
            "harness": harness,
            "model": model,
            "until": _format_z(until_dt),
            "reason": reason,
            "source": source,
            "role": role,
            "updated_at": _format_z(resolved_now),
            "consecutive_hits": consecutive_hits,
        }
        payload = {"version": LEDGER_VERSION, "restrictions": restrictions}
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, payload)
        return True
    except OSError as exc:
        logger.warning("role quota ledger write failed: %s", exc)
        return False
    finally:
        if lock is not None:
            lock.release()


@dataclass(frozen=True)
class HarnessBlock:
    harness: str
    until: datetime
    evidence: str
    consecutive_hits: int
    episode_started_at: datetime | None
    alerted_at: datetime | None
    stage_a_green_at: datetime | None
    resumed_at: datetime | None
    affected: tuple[tuple[str, int], ...] = ()

    @property
    def episode_open(self) -> bool:
        return self.resumed_at is None


@dataclass(frozen=True)
class ArmOutcome:
    block: HarnessBlock | None
    new_episode: bool = False


def _backoff_window(base: timedelta, hits: int) -> timedelta:
    return min(base * (2 ** min(max(hits, 1) - 1, 3)), MAX_ESCALATED_BACKOFF)


def _parse_block(record: Any) -> HarnessBlock | None:
    if not isinstance(record, dict):
        return None
    harness = record.get("harness")
    until = parse_iso_timestamp(record.get("until"))
    if not isinstance(harness, str) or until is None:
        return None
    hits = record.get("consecutive_hits", 1)
    affected: list[tuple[str, int]] = []
    raw_affected = record.get("affected")
    if isinstance(raw_affected, dict):
        for repo, issues in raw_affected.items():
            if isinstance(repo, str) and isinstance(issues, list):
                affected.extend((repo, n) for n in issues if isinstance(n, int))
    return HarnessBlock(
        harness=harness,
        until=until,
        evidence=str(record.get("evidence") or ""),
        consecutive_hits=hits if isinstance(hits, int) and hits >= 1 else 1,
        episode_started_at=parse_iso_timestamp(record.get("episode_started_at")),
        alerted_at=parse_iso_timestamp(record.get("alerted_at")),
        stage_a_green_at=parse_iso_timestamp(record.get("stage_a_green_at")),
        resumed_at=parse_iso_timestamp(record.get("resumed_at")),
        affected=tuple(sorted(set(affected))),
    )


def read_harness_block(harness: str) -> HarnessBlock | None:
    record = (
        _read_raw(ledger_path()).get("restrictions", {}).get(_key(harness, HARNESS_WIDE_MODEL))
    )
    return _parse_block(record)


def _update_harness_record(
    harness: str, mutate: Callable[[dict[str, Any] | None], dict[str, Any] | None]
) -> HarnessBlock | None:
    path = ledger_path()
    lock = _acquire_lock(path.with_name(LEDGER_LOCK_FILENAME))
    if lock is None:
        logger.warning("role quota ledger lock busy; writing without it")
    try:
        raw = _read_raw(path)
        restrictions = dict(raw.get("restrictions", {}))
        key = _key(harness, HARNESS_WIDE_MODEL)
        existing = restrictions.get(key)
        updated = mutate(existing if isinstance(existing, dict) else None)
        if updated is None:
            return _parse_block(existing)
        restrictions[key] = updated
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, {"version": LEDGER_VERSION, "restrictions": restrictions})
        return _parse_block(updated)
    except OSError as exc:
        logger.warning("role quota ledger write failed: %s", exc)
        return None
    finally:
        if lock is not None:
            lock.release()


def arm_harness_block(
    harness: str,
    *,
    base_window: timedelta,
    evidence: str | None,
    source: str,
    now: datetime | None = None,
    escalate: bool = True,
    affected: tuple[str, int] | None = None,
) -> ArmOutcome:
    resolved_now = (now if now is not None else datetime.now(UTC)).replace(microsecond=0)
    state: dict[str, bool] = {"new_episode": False}

    def mutate(existing: dict[str, Any] | None) -> dict[str, Any] | None:
        block = _parse_block(existing)
        new_episode = block is None or not block.episode_open
        if block is None or new_episode:
            hits, until = 1, resolved_now + base_window
            started, alerted = resolved_now, None
            issues_by_repo: dict[str, list[int]] = {}
            stage_a = None
        else:
            hits, until = block.consecutive_hits, block.until
            started, alerted = block.episode_started_at or resolved_now, block.alerted_at
            issues_by_repo = {}
            for repo, issue in block.affected:
                issues_by_repo.setdefault(repo, []).append(issue)
            stage_a = block.stage_a_green_at
            if block.until <= resolved_now:
                stage_a = None
                if escalate:
                    hits += 1
                    until = resolved_now + _backoff_window(base_window, hits)
                else:
                    until = resolved_now + base_window
        if affected is not None:
            repo, issue = affected
            bucket = issues_by_repo.setdefault(repo, [])
            if issue not in bucket:
                bucket.append(issue)
        state["new_episode"] = new_episode
        record: dict[str, Any] = {
            "harness": harness,
            "model": HARNESS_WIDE_MODEL,
            "until": _format_z(until),
            "reason": HARNESS_AUTH_REASON,
            "source": source,
            "role": "",
            "updated_at": _format_z(resolved_now),
            "consecutive_hits": hits,
            "evidence": evidence or (block.evidence if block is not None else ""),
            "episode_started_at": _format_z(started),
            "alerted_at": _format_z(alerted) if alerted is not None else None,
            "stage_a_green_at": _format_z(stage_a) if stage_a is not None else None,
            "resumed_at": None,
            "affected": {repo: sorted(issues) for repo, issues in sorted(issues_by_repo.items())},
        }
        return record

    block = _update_harness_record(harness, mutate)
    if block is None:
        return ArmOutcome(None)
    return ArmOutcome(block, new_episode=state["new_episode"])


def claim_harness_alert(harness: str, *, now: datetime | None = None) -> HarnessBlock | None:
    resolved_now = (now if now is not None else datetime.now(UTC)).replace(microsecond=0)
    state = {"claimed": False}

    def mutate(existing: dict[str, Any] | None) -> dict[str, Any] | None:
        block = _parse_block(existing)
        if existing is None or block is None or not block.episode_open or block.alerted_at:
            return None
        state["claimed"] = True
        return {**existing, "alerted_at": _format_z(resolved_now)}

    block = _update_harness_record(harness, mutate)
    return block if state["claimed"] else None


def mark_stage_a_green(harness: str, *, now: datetime | None = None) -> bool:
    resolved_now = (now if now is not None else datetime.now(UTC)).replace(microsecond=0)

    def mutate(existing: dict[str, Any] | None) -> dict[str, Any] | None:
        block = _parse_block(existing)
        if existing is None or block is None or not block.episode_open:
            return None
        return {**existing, "stage_a_green_at": _format_z(resolved_now)}

    block = _update_harness_record(harness, mutate)
    return block is not None and block.episode_open and block.stage_a_green_at is not None


def mark_harness_resumed(harness: str, *, now: datetime | None = None) -> HarnessBlock | None:
    resolved_now = (now if now is not None else datetime.now(UTC)).replace(microsecond=0)
    state = {"ended": False}

    def mutate(existing: dict[str, Any] | None) -> dict[str, Any] | None:
        block = _parse_block(existing)
        if existing is None or block is None or not block.episode_open:
            return None
        state["ended"] = True
        return {**existing, "resumed_at": _format_z(resolved_now)}

    block = _update_harness_record(harness, mutate)
    return block if state["ended"] else None


def session_stamp(role: str, harness: str, model: str, chain_index: int) -> dict[str, Any]:
    return {"role": role, "harness": harness, "model": model, "chain_index": chain_index}


def sidecar_path_for(sessions_dir: Path, harness: str, number: int) -> Path | None:
    capabilities = HARNESS_REGISTRY.get(harness)
    if capabilities is None:
        return None
    from . import adapter_fate_profile

    profile = adapter_fate_profile.profile_for(capabilities.adapter_kind)
    if profile is None or profile.sidecar is None:
        return None
    return profile.sidecar.path(sessions_dir, number)


def _view_kind_to_harness(adapter_kind: str) -> str | None:
    for name, capabilities in HARNESS_REGISTRY.items():
        if capabilities.adapter_kind == adapter_kind:
            return name
    return None


def stamp_session(sidecar: Path | None, stamp: Mapping[str, Any]) -> bool:
    if sidecar is None or not sidecar.exists():
        return False
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return False
        payload[SESSION_ROLE_KEY] = dict(stamp)
        write_json_atomic(sidecar, payload)
        return True
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("role stamp on %s failed: %s", sidecar, exc)
        return False


def _session_stamp_for(
    sessions_dir: Path, adapter_kind: str, number: int
) -> Mapping[str, Any] | None:
    harness = _view_kind_to_harness(adapter_kind)
    sidecar = sidecar_path_for(sessions_dir, harness, number) if harness else None
    if sidecar is None:
        return None
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    stamp = payload.get(SESSION_ROLE_KEY) if isinstance(payload, dict) else None
    return stamp if isinstance(stamp, Mapping) else None


def _record_from_stamp(
    stamp: Mapping[str, Any], until: str | datetime, *, reason: str | None, source: str
) -> bool:
    harness, model = stamp.get("harness"), stamp.get("model")
    if not isinstance(harness, str) or not isinstance(model, str):
        return False
    return record_restriction(
        harness, model, until, reason=reason, source=source, role=str(stamp.get("role") or "")
    )


def record_from_sidecar_payload(
    payload: Mapping[str, Any],
    until: str | datetime | None,
    *,
    reason: str | None,
    source: str,
) -> bool:
    stamp = payload.get(SESSION_ROLE_KEY) if isinstance(payload, Mapping) else None
    if not isinstance(stamp, Mapping) or until is None:
        return False
    return _record_from_stamp(stamp, until, reason=reason, source=source)


def record_classified_death(
    payload: Mapping[str, Any],
    failure_kind: str | None,
    until: str | None,
    *,
    source: str,
    harness: str | None = None,
    evidence: str | None = None,
    repo: str | None = None,
) -> bool:
    if failure_kind == HARNESS_AUTH_REASON:
        stamp = payload.get(SESSION_ROLE_KEY) if isinstance(payload, Mapping) else None
        resolved = harness or (stamp.get("harness") if isinstance(stamp, Mapping) else None)
        if not isinstance(resolved, str) or not resolved:
            return False
        issue = payload.get("issue_number") if isinstance(payload, Mapping) else None
        return (
            arm_harness_block(
                resolved,
                base_window=HARNESS_AUTH_BASE_WINDOW,
                evidence=evidence,
                source=source,
                affected=(repo, issue)
                if isinstance(repo, str) and isinstance(issue, int)
                else None,
            ).block
            is not None
        )
    if failure_kind not in RESTRICTING_FAILURE_KINDS:
        return False
    return record_from_sidecar_payload(payload, until, reason=failure_kind, source=source)


def record_for_session(
    sessions_dir: Path,
    adapter_kind: str,
    number: int,
    until: str | datetime | None,
    *,
    reason: str | None,
    source: str,
) -> bool:
    if until is None:
        return False
    stamp = _session_stamp_for(sessions_dir, adapter_kind, number)
    if stamp is None:
        return False
    return _record_from_stamp(stamp, until, reason=reason, source=source)


def role_key_for_session(
    sessions_dir: Path, adapter_kind: str, number: int
) -> tuple[str, str] | None:
    stamp = _session_stamp_for(sessions_dir, adapter_kind, number)
    if stamp is None:
        return None
    stamped_harness, stamped_model = stamp.get("harness"), stamp.get("model")
    if not isinstance(stamped_harness, str) or not isinstance(stamped_model, str):
        return None
    return (stamped_harness, stamped_model)


def role_key_for_view(sessions_dir: Path, view: Any) -> tuple[str | None, str | None]:
    return role_key_for_session(sessions_dir, view.adapter_kind, view.issue_number) or (None, None)


def record_view(
    sessions_dir: Path,
    view: Any,
    until: str | datetime | None,
    source: str,
    write_gate: Any = None,
    reason: str = "quota_exhausted",
) -> bool:
    if write_gate is not None and getattr(write_gate, "dry_run", False):
        return False
    return record_for_session(
        sessions_dir, view.adapter_kind, view.issue_number, until, reason=reason, source=source
    )
