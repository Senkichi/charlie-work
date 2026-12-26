from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Iterable, Mapping

from .atomic_write import write_json_atomic

if TYPE_CHECKING:
    from .config import ApiBudgetConfig, ApiProviderConfig

logger = logging.getLogger(__name__)

LEDGER_FILENAME = "api-budget.json"

_SETTLE_KEY: tuple[str, ...] = ("issue", "started_at", "session_id")


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0


@dataclass(frozen=True)
class DayBucket:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    usd: float = 0.0


@dataclass(frozen=True)
class SessionEntry:
    issue: int
    session_id: str
    provider: str
    model: str
    started_at: str
    ended_at: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    usd: float
    duration_s: float
    outcome: str


@dataclass(frozen=True)
class Ledger:
    days: Mapping[str, DayBucket] = field(default_factory=lambda: MappingProxyType({}))
    lifetime_usd: float = 0.0
    sessions: tuple[SessionEntry, ...] = ()


@dataclass(frozen=True)
class BudgetStatus:
    spent_today_usd: float
    lifetime_spent_usd: float
    daily_headroom: bool
    lifetime_headroom: bool


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        return max(0, int(value))
    except (OverflowError, ValueError):
        return default


def _usage_from_usage_dict(usage: Mapping[str, Any]) -> Usage:
    input_tokens = _to_int(usage.get("input_tokens")) + _to_int(
        usage.get("cache_creation_input_tokens")
    )
    output_tokens = _to_int(usage.get("output_tokens"))
    cached_tokens = _to_int(usage.get("cache_read_input_tokens"))
    return Usage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
    )


def usage_from_events(events: Iterable[dict[str, Any]]) -> Usage:
    result_usage: Mapping[str, Any] | None = None
    assistant_by_msg_id: dict[str, Mapping[str, Any]] = {}
    assistant_no_id: list[Mapping[str, Any]] = []

    for event in events:
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype == "result":
            usage = event.get("usage")
            if isinstance(usage, dict):
                result_usage = usage
        elif etype == "assistant":
            message = event.get("message")
            if not isinstance(message, dict):
                continue
            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue
            msg_id = message.get("id")
            if msg_id:
                existing = assistant_by_msg_id.get(msg_id)
                if existing is None or _to_int(usage.get("output_tokens")) > _to_int(
                    existing.get("output_tokens")
                ):
                    assistant_by_msg_id[msg_id] = usage
            else:
                assistant_no_id.append(usage)

    if result_usage is not None:
        return _usage_from_usage_dict(result_usage)

    total_in = 0
    total_out = 0
    total_cached = 0
    for usage in (*assistant_by_msg_id.values(), *assistant_no_id):
        u = _usage_from_usage_dict(usage)
        total_in += u.input_tokens
        total_out += u.output_tokens
        total_cached += u.cached_tokens
    return Usage(total_in, total_out, total_cached)


def cost_usd(usage: Usage, provider_config: ApiProviderConfig) -> float:
    usd = (
        (usage.input_tokens / 1_000_000.0) * provider_config.input_usd_per_mtok
        + (usage.output_tokens / 1_000_000.0) * provider_config.output_usd_per_mtok
        + (usage.cached_tokens / 1_000_000.0) * provider_config.cached_input_usd_per_mtok
    )
    return round(usd, 8)


def _daily_reserve(budget_config: ApiBudgetConfig) -> float:
    if budget_config.max_usd_per_session > 0:
        return budget_config.max_usd_per_session
    return budget_config.preflight_reserve_usd


def budget_status(ledger: Ledger, budget_config: ApiBudgetConfig, today: str) -> BudgetStatus:
    spent_today = ledger.days.get(today, DayBucket()).usd
    reserve = _daily_reserve(budget_config)
    daily_headroom = (spent_today + reserve) <= budget_config.max_usd_per_day
    lifetime_headroom = ledger.lifetime_usd < budget_config.lifetime_usd
    return BudgetStatus(
        spent_today_usd=spent_today,
        lifetime_spent_usd=ledger.lifetime_usd,
        daily_headroom=daily_headroom,
        lifetime_headroom=lifetime_headroom,
    )


def _session_key(entry: SessionEntry) -> tuple[int, str, str]:
    return (entry.issue, entry.started_at, entry.session_id)


def _utc_date_from_iso(iso_ts: str) -> str:
    if not iso_ts:
        return ""
    try:
        parsed = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    parsed = parsed.astimezone(UTC)
    return parsed.strftime("%Y-%m-%d")


def settle_session(ledger: Ledger, session_entry: SessionEntry) -> Ledger:
    new_key = _session_key(session_entry)
    for existing in ledger.sessions:
        if _session_key(existing) == new_key:
            return ledger

    day_key = _utc_date_from_iso(session_entry.started_at)
    new_days = dict(ledger.days)
    if day_key:
        current = new_days.get(day_key, DayBucket())
        new_days[day_key] = DayBucket(
            input_tokens=current.input_tokens + session_entry.input_tokens,
            output_tokens=current.output_tokens + session_entry.output_tokens,
            cached_tokens=current.cached_tokens + session_entry.cached_tokens,
            usd=round(current.usd + session_entry.usd, 8),
        )
    return Ledger(
        days=MappingProxyType(new_days),
        lifetime_usd=round(ledger.lifetime_usd + session_entry.usd, 8),
        sessions=(*ledger.sessions, session_entry),
    )


def _quarantine_ledger(path: Path, exc: BaseException) -> None:
    quarantine = path.with_name(
        f"{path.name}.corrupt-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    )
    logger.error(
        "API budget ledger %s is unrecoverable (%s: %s); quarantining to %s",
        path,
        type(exc).__name__,
        exc,
        quarantine,
    )
    try:
        path.replace(quarantine)
    except OSError as move_err:
        logger.error("Failed to quarantine ledger %s: %s", path, move_err)


def _ledger_from_dict(data: Any) -> Ledger:
    if not isinstance(data, dict):
        return Ledger()
    raw_days = data.get("days")
    days: dict[str, DayBucket] = {}
    if isinstance(raw_days, dict):
        for date_key, bucket in raw_days.items():
            if not isinstance(bucket, dict):
                continue
            days[str(date_key)] = DayBucket(
                input_tokens=_to_int(bucket.get("input_tokens")),
                output_tokens=_to_int(bucket.get("output_tokens")),
                cached_tokens=_to_int(bucket.get("cached_tokens")),
                usd=float(bucket.get("usd") or 0.0),
            )
    raw_sessions = data.get("sessions")
    sessions: list[SessionEntry] = []
    if isinstance(raw_sessions, list):
        for entry in raw_sessions:
            if not isinstance(entry, dict):
                continue
            try:
                sessions.append(
                    SessionEntry(
                        issue=int(entry.get("issue") or 0),
                        session_id=str(entry.get("session_id") or ""),
                        provider=str(entry.get("provider") or ""),
                        model=str(entry.get("model") or ""),
                        started_at=str(entry.get("started_at") or ""),
                        ended_at=str(entry.get("ended_at") or ""),
                        input_tokens=_to_int(entry.get("input_tokens")),
                        output_tokens=_to_int(entry.get("output_tokens")),
                        cached_tokens=_to_int(entry.get("cached_tokens")),
                        usd=float(entry.get("usd") or 0.0),
                        duration_s=float(entry.get("duration_s") or 0.0),
                        outcome=str(entry.get("outcome") or ""),
                    )
                )
            except (TypeError, ValueError):
                continue
    return Ledger(
        days=MappingProxyType(days),
        lifetime_usd=float(data.get("lifetime_usd") or 0.0),
        sessions=tuple(sessions),
    )


def ledger_to_dict(ledger: Ledger) -> dict[str, Any]:
    return {
        "days": {
            date_key: {
                "input_tokens": bucket.input_tokens,
                "output_tokens": bucket.output_tokens,
                "cached_tokens": bucket.cached_tokens,
                "usd": bucket.usd,
            }
            for date_key, bucket in ledger.days.items()
        },
        "lifetime_usd": ledger.lifetime_usd,
        "sessions": [
            {
                "issue": entry.issue,
                "session_id": entry.session_id,
                "provider": entry.provider,
                "model": entry.model,
                "started_at": entry.started_at,
                "ended_at": entry.ended_at,
                "input_tokens": entry.input_tokens,
                "output_tokens": entry.output_tokens,
                "cached_tokens": entry.cached_tokens,
                "usd": entry.usd,
                "duration_s": entry.duration_s,
                "outcome": entry.outcome,
            }
            for entry in ledger.sessions
        ],
    }


def load_ledger(path: Path) -> Ledger:
    if not path.exists():
        return Ledger()
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
        return _ledger_from_dict(data)
    except (json.JSONDecodeError, LookupError, ValueError, TypeError) as exc:
        _quarantine_ledger(path, exc)
        return Ledger()
    except OSError as exc:
        _quarantine_ledger(path, exc)
        return Ledger()


def save_ledger(path: Path, ledger: Ledger) -> None:
    write_json_atomic(path, ledger_to_dict(ledger))


def settle_session_to_disk(path: Path, entry: SessionEntry) -> bool:
    from .state import StateLockBusy, advisory_file_lock

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with advisory_file_lock(path):
            ledger = load_ledger(path)
            ledger = settle_session(ledger, entry)
            save_ledger(path, ledger)
    except StateLockBusy:
        logger.warning(
            "api budget ledger lock busy at %s; skipping settlement of issue %s "
            "(best-effort accounting — ledger consistency preserved, one record may be lost)",
            path,
            entry.issue,
        )
        return False
    return True


def ledger_path(state_dir: Path | str) -> Path:
    return Path(state_dir) / LEDGER_FILENAME


@dataclass(frozen=True)
class GitHubRateWindow:
    resource: str
    limit: int
    remaining: int
    reset_epoch: int
    observed_epoch: float


@dataclass(frozen=True)
class GitHubRateBudget:
    windows: tuple[GitHubRateWindow, ...] = ()


def _header_int(values: Mapping[str, str], name: str) -> int | None:
    raw = values.get(name)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def window_supersedes(candidate: GitHubRateWindow, current: GitHubRateWindow) -> bool:
    return candidate.reset_epoch > current.reset_epoch or (
        candidate.reset_epoch == current.reset_epoch and candidate.remaining <= current.remaining
    )


def observe_github_rate(
    budget: GitHubRateBudget, headers: Iterable[tuple[str, str]], now: float
) -> GitHubRateBudget:
    values = {name.lower(): value for name, value in headers}
    limit = _header_int(values, "x-ratelimit-limit")
    remaining = _header_int(values, "x-ratelimit-remaining")
    reset = _header_int(values, "x-ratelimit-reset")
    if limit is None or remaining is None or reset is None:
        return budget
    resource = values.get("x-ratelimit-resource") or "core"
    window = GitHubRateWindow(resource, limit, remaining, reset, now)
    current = next((w for w in budget.windows if w.resource == resource), None)
    if current is not None and not window_supersedes(window, current):
        return budget
    kept = tuple(w for w in budget.windows if w.resource != resource)
    return GitHubRateBudget(windows=(*kept, window))


def github_headroom(
    budget: GitHubRateBudget, resource: str, now: float
) -> GitHubRateWindow | None:
    for window in budget.windows:
        if window.resource == resource:
            return window if window.reset_epoch > now else None
    return None


@dataclass(frozen=True)
class GitHubUsedMark:
    resource: str
    reset_epoch: int
    used: int


@dataclass(frozen=True)
class GitHubUsedCursor:
    marks: tuple[GitHubUsedMark, ...] = ()


@dataclass(frozen=True)
class GitHubSample:
    resource: str
    used: int | None
    reset_epoch: int | None
    remaining: int | None
    limit: int | None


def sample_github_rate(headers: Iterable[tuple[str, str]]) -> GitHubSample:
    values = {name.lower(): value for name, value in headers}
    limit = _header_int(values, "x-ratelimit-limit")
    remaining = _header_int(values, "x-ratelimit-remaining")
    used = _header_int(values, "x-ratelimit-used")
    if used is None and limit is not None and remaining is not None:
        used = limit - remaining
    reset = _header_int(values, "x-ratelimit-reset")
    resource = values.get("x-ratelimit-resource") or "core"
    return GitHubSample(resource, used, reset, remaining, limit)


def advance_used_cursor(
    cursor: GitHubUsedCursor, sample: GitHubSample
) -> tuple[GitHubUsedCursor, int]:
    if sample.used is None or sample.reset_epoch is None:
        return cursor, 0
    window = (sample.resource, sample.reset_epoch)
    current = next((m for m in cursor.marks if (m.resource, m.reset_epoch) == window), None)
    if current is not None and sample.used <= current.used:
        return cursor, 0
    mark = GitHubUsedMark(*window, sample.used)
    marks = tuple(m for m in cursor.marks if (m.resource, m.reset_epoch) != window) + (mark,)
    cutoff = max(m.reset_epoch for m in marks if m.resource == sample.resource) - 3600
    marks = tuple(m for m in marks if m.resource != sample.resource or m.reset_epoch >= cutoff)
    return GitHubUsedCursor(marks), 0 if current is None else sample.used - current.used


@dataclass(frozen=True)
class GitHubSpendEntry:
    capability: str
    resource: str
    requests: int = 0
    points: int = 0
    unmetered_requests: int = 0


@dataclass(frozen=True)
class GitHubSpend:
    entries: tuple[GitHubSpendEntry, ...] = ()

    @property
    def requests(self) -> int:
        return sum(e.requests for e in self.entries)

    @property
    def points(self) -> int:
        return sum(e.points for e in self.entries)

    def points_by_resource(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for entry in self.entries:
            totals[entry.resource] = totals.get(entry.resource, 0) + entry.points
        return totals


def record_github_spend(
    spend: GitHubSpend, capability: str, resource: str, *, points: int, metered: bool
) -> GitHubSpend:
    current = next(
        (e for e in spend.entries if e.capability == capability and e.resource == resource),
        GitHubSpendEntry(capability, resource),
    )
    updated = GitHubSpendEntry(
        capability,
        resource,
        current.requests + 1,
        current.points + points,
        current.unmetered_requests + (0 if metered else 1),
    )
    kept = tuple(
        e for e in spend.entries if not (e.capability == capability and e.resource == resource)
    )
    return GitHubSpend((*kept, updated))


__all__ = [
    "LEDGER_FILENAME",
    "Usage",
    "DayBucket",
    "SessionEntry",
    "Ledger",
    "usage_from_events",
    "cost_usd",
    "budget_status",
    "settle_session",
    "settle_session_to_disk",
    "load_ledger",
    "save_ledger",
    "ledger_to_dict",
    "ledger_path",
    "GitHubRateWindow",
    "GitHubRateBudget",
    "observe_github_rate",
    "github_headroom",
    "window_supersedes",
    "GitHubSample",
    "GitHubSpend",
    "GitHubSpendEntry",
    "GitHubUsedCursor",
    "GitHubUsedMark",
    "advance_used_cursor",
    "record_github_spend",
    "sample_github_rate",
]
