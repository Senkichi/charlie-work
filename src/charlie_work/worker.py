import json
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from enum import Enum
from json import JSONDecodeError
from os import stat_result
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .claude_code import (
    ClaudeWorkerRecord,
    read_worker_records,
)
from .claude_tool_calls import last_tool_call_timestamp
from .config import WRITER_MARKER_FILENAME, OrchestratorConfig
from .devin_shell import SessionRecord, read_session_records
from .post_mortem import (
    RealActivityProbe,
    _events_path_from_log,
    real_activity_for_worker,
)
from . import host as _host

logger = logging.getLogger(__name__)


if TYPE_CHECKING:
    from .write_gate import WriteGate

_SHIM_MARKER = "[shim] .devin infra materialized"

OPENCODE_STREAM_ERROR_QUIET_MINUTES = 5


def _log_has_shim_marker(log_path: Path) -> bool:
    if not log_path.exists():
        return False

    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        return _SHIM_MARKER in log_text
    except OSError:
        return False


def _log_is_stalled_at_shim(
    log_path: Path,
    grace_minutes: int,
    now: datetime,
    *,
    real_activity_probe: RealActivityProbe | None = None,
) -> bool:
    from datetime import UTC

    if not log_path.exists():
        return False

    try:
        log_stat = log_path.stat()
        log_mtime = datetime.fromtimestamp(log_stat.st_mtime, tz=UTC)
        log_size = log_stat.st_size

        if log_size > 1024:
            return False

        if not _log_has_shim_marker(log_path):
            return False

        age = now - log_mtime
        if age <= timedelta(minutes=grace_minutes):
            return False

        if real_activity_probe is not None and real_activity_probe.is_fresh(grace_minutes):
            return False
        elif _real_activity_is_inconclusive(real_activity_probe):
            return False

        return True
    except OSError:
        return False


class WorkerHealth(Enum):
    HEALTHY = "healthy"
    SLOW = "slow"
    STALLED = "stalled"
    RUNAWAY = "runaway"
    DEAD = "dead"
    ORPHANED = "orphaned"


@dataclass(frozen=True)
class UsageSnapshot:
    tokens: int | None = None
    cost_usd: float | None = None


def parse_cumulative_usage(events_path: Path) -> UsageSnapshot | None:
    if not events_path.exists():
        return None

    tokens = None
    cost_usd = None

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

                if not isinstance(event, dict):
                    continue

                if "tokens" in event and isinstance(event["tokens"], int):
                    tokens = event["tokens"]
                if "cost_usd" in event and isinstance(event["cost_usd"], (int, float)):
                    cost_usd = float(event["cost_usd"])

    except OSError:
        return None

    if tokens is None and cost_usd is None:
        return None

    return UsageSnapshot(tokens=tokens, cost_usd=cost_usd)


@dataclass(frozen=True)
class WorkerView:
    adapter_kind: str
    issue_number: int
    repo_key: str
    pid: int | None
    started_at: str
    process_start_time: float | None
    log_path: str
    worktree_path: str
    error: str | None
    failure_kind: str | None
    reclaimed: str | None
    branch: str = ""
    last_activity_at: str | None = None
    log_bytes: int | None = None
    rate_limit_defer_until: str | None = None
    inconclusive_probe_deferred_count: int = 0
    session_id: str | None = None
    provider: str = ""
    tool_released_at: str | None = None

    def is_alive(self) -> bool:
        from . import worker_fate

        if worker_fate.profile_for(self.adapter_kind) is None:
            return False
        return worker_fate.is_alive(self.pid, self.process_start_time)

    def log_stat(self) -> stat_result | None:
        try:
            return Path(self.log_path).stat()
        except OSError:
            return None

    def _remove_writer_marker(self) -> None:
        if not self.worktree_path or not self.session_id:
            return
        marker_path = Path(self.worktree_path) / WRITER_MARKER_FILENAME
        try:
            if not marker_path.exists():
                return
            with marker_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and data.get("session_id") == self.session_id:
                marker_path.unlink()
        except (OSError, json.JSONDecodeError):
            pass

    def reap_sidecar(
        self,
        sessions_dir: Path,
        *,
        api_config: Any = None,
        state_dir: Path | str | None = None,
        write_gate: "WriteGate | None" = None,
    ) -> None:
        from . import worker_fate

        profile = worker_fate.profile_for(self.adapter_kind)
        if profile is None or profile.sidecar is None:
            return
        sidecar_path = profile.sidecar.path(sessions_dir, self.issue_number)
        if self.adapter_kind == "api" and api_config is not None and state_dir is not None:
            self._settle_api_budget(sidecar_path, api_config, state_dir)
        self._release_cloud_session(sidecar_path, sessions_dir, write_gate)

        try:
            sidecar_path.unlink(missing_ok=True)
        except OSError:
            pass
        if self.adapter_kind == "opencode":
            from .opencode_log import opencode_data_dir

            shutil.rmtree(opencode_data_dir(sessions_dir, self.issue_number), ignore_errors=True)

        self._remove_writer_marker()

    def _release_cloud_session(
        self, sidecar_path: Path, sessions_dir: Path, write_gate: "WriteGate | None"
    ) -> None:
        try:
            from . import cloud_worker

            if self.adapter_kind != cloud_worker.ADAPTER_KIND:
                return
            cloud_worker.release_on_reap(
                sidecar_path, sessions_dir, self.issue_number, write_gate=write_gate
            )
        except Exception:
            logger.warning(
                "issue %s: starting the cloud session release failed; reap continues",
                self.issue_number,
                exc_info=True,
            )

    def _settle_api_budget(
        self,
        sidecar_path: Path,
        api_config: Any,
        state_dir: Path | str,
    ) -> None:
        from .api_budget import (
            SessionEntry,
            cost_usd,
            ledger_path,
            settle_session_to_disk,
            usage_from_events,
        )
        from .claude_code import iter_claude_events

        try:
            provider_name = ""
            try:
                with sidecar_path.open("r", encoding="utf-8") as handle:
                    sidecar = json.load(handle)
                if isinstance(sidecar, dict):
                    provider_name = str(sidecar.get("provider") or "")
            except (OSError, json.JSONDecodeError):
                pass

            provider_cfg = api_config.providers.get(provider_name) if provider_name else None
            if provider_cfg is None:
                logger.warning(
                    "api budget settlement skipped for issue %s: no pricing "
                    "configured for provider %r (session cost not recorded)",
                    self.issue_number,
                    provider_name or "",
                )
                return

            events_path = _events_path_from_log(Path(self.log_path))
            usage = usage_from_events(iter_claude_events(events_path))
            usd = cost_usd(usage, provider_cfg)
            ended_at = (
                datetime.now(timezone.utc)
                .replace(microsecond=0)
                .isoformat()
                .replace("+00:00", "Z")
            )
            entry = SessionEntry(
                issue=self.issue_number,
                session_id=self.session_id or "",
                provider=provider_name,
                model=provider_cfg.model,
                started_at=self.started_at,
                ended_at=ended_at,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_tokens=usage.cached_tokens,
                usd=usd,
                duration_s=self.runtime_seconds(),
                outcome=self.failure_kind or "reaped",
            )
            settle_session_to_disk(ledger_path(state_dir), entry)
        except Exception:
            logger.warning(
                "api budget settlement failed for issue %s; reap continues",
                self.issue_number,
                exc_info=True,
            )

    def runtime_seconds(self) -> float:
        from datetime import UTC

        try:
            started_at = datetime.fromisoformat(self.started_at)
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=UTC)
            now = datetime.now(UTC)
            return (now - started_at).total_seconds()
        except (ValueError, TypeError):
            return 0.0


def _parse_started_at(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except (ValueError, TypeError):
        return None


def _real_activity_is_fresh(probe: RealActivityProbe | None, stall_minutes: int) -> bool:
    if probe is None:
        return False
    return probe.is_fresh(stall_minutes)


def _real_activity_is_inconclusive(probe: RealActivityProbe | None) -> bool:
    if probe is None or not probe.sources:
        return False
    return probe.latest_timestamp is None


def _next_inconclusive_probe_deferred_count(
    view: WorkerView,
    probe: RealActivityProbe | None,
    health: WorkerHealth,
) -> int:
    if view.is_alive() or health is WorkerHealth.DEAD:
        return 0
    if _real_activity_is_inconclusive(probe) and health is WorkerHealth.HEALTHY:
        return view.inconclusive_probe_deferred_count + 1
    return 0


def is_worker_confirmed_dead(
    view: WorkerView,
    config: OrchestratorConfig,
    now: datetime,
    sessions_dir: Path,
    *,
    persist_inconclusive_probe_counter: bool = True,
) -> bool:
    if view.is_alive():
        return False

    if view.pid is None or view.pid <= 0:
        update_worker_log_stat(sessions_dir, view)
        return True

    probe = real_activity_probe_for(view, config, now)
    health = classify_worker_health(view, config, now, probe)

    if persist_inconclusive_probe_counter or view.error is not None:
        new_deferred_count = _next_inconclusive_probe_deferred_count(view, probe, health)
        update_worker_log_stat(
            sessions_dir,
            view,
            inconclusive_probe_deferred_count=new_deferred_count,
        )

    return health is WorkerHealth.DEAD


def classify_worker_health(
    view: WorkerView,
    config: OrchestratorConfig,
    now: datetime,
    real_activity_probe: RealActivityProbe | None = None,
) -> WorkerHealth:
    from datetime import UTC, timedelta

    started_at = _parse_started_at(view.started_at)

    if not view.is_alive():
        if _real_activity_is_fresh(real_activity_probe, config.watchdog.stall_minutes):
            pass
        elif _real_activity_is_inconclusive(real_activity_probe):
            if (
                view.inconclusive_probe_deferred_count
                < config.watchdog.max_inconclusive_probe_deferrals
            ):
                pass
            else:
                return WorkerHealth.DEAD
        else:
            return WorkerHealth.DEAD

    log_path = Path(view.log_path)
    terminal_error_markers = config.watchdog.terminal_error_markers

    has_terminal_error = False
    has_provider_suspension = False
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        lines = log_text.splitlines()
        if lines:
            last_log_line = lines[-1].strip()
            from .failure_classifier import _parse_event

            if _parse_event(last_log_line) is None:
                for pattern in terminal_error_markers:
                    if pattern in last_log_line:
                        has_terminal_error = True
                        break
        if view.adapter_kind == "api":
            from .failure_classifier import _provider_suspension_in_tail

            tail = log_text[-2048:] if len(log_text) > 2048 else log_text
            if _provider_suspension_in_tail(tail):
                has_provider_suspension = True
        else:
            from . import worker_fate
            from .throttle_signatures import match_quota_tail

            profile = worker_fate.profile_for(view.adapter_kind)
            if profile is not None and profile.log_digest is not None:
                digest = profile.log_digest(log_text)
                if digest and (
                    match_quota_tail(digest, config.runtime.quota_error_markers)
                    or (
                        (log_stat := view.log_stat()) is not None
                        and now - datetime.fromtimestamp(log_stat.st_mtime, tz=UTC)
                        >= timedelta(minutes=OPENCODE_STREAM_ERROR_QUIET_MINUTES)
                    )
                ):
                    has_provider_suspension = True
    except OSError:
        pass

    if has_terminal_error or has_provider_suspension:
        return WorkerHealth.DEAD

    log_stat = view.log_stat()
    if log_stat is not None:
        log_mtime = datetime.fromtimestamp(log_stat.st_mtime, tz=UTC)
        age = now - log_mtime
        is_stalled_by_mtime = age > timedelta(minutes=config.watchdog.stall_minutes)

        if is_stalled_by_mtime:
            if _real_activity_is_fresh(real_activity_probe, config.watchdog.stall_minutes):
                pass
            elif _real_activity_is_inconclusive(real_activity_probe):
                pass
            else:
                return WorkerHealth.STALLED

    if started_at is not None:
        wall_clock_age = now - started_at
        if wall_clock_age > timedelta(minutes=config.watchdog.wall_clock_minutes):
            return WorkerHealth.RUNAWAY if config.watchdog.wall_clock_kill else WorkerHealth.SLOW

    if view.adapter_kind == "claude-code":
        events_path = _events_path_from_log(log_path)
        if events_path.exists():
            last_tool_call_at = last_tool_call_timestamp(events_path)
            log_stat = view.log_stat()
            if log_stat is not None:
                log_mtime = datetime.fromtimestamp(log_stat.st_mtime, tz=UTC)
                log_still_advancing = (now - log_mtime) < timedelta(
                    minutes=config.watchdog.stall_minutes
                )

                if last_tool_call_at is not None or started_at is not None:
                    no_new_tool_call_for = now - (last_tool_call_at or started_at)

                    if log_still_advancing and no_new_tool_call_for > timedelta(
                        minutes=config.watchdog.loop_stall_multiplier
                        * config.watchdog.stall_minutes
                    ):
                        return (
                            WorkerHealth.RUNAWAY
                            if config.watchdog.loop_kill
                            else WorkerHealth.SLOW
                        )
    elif view.adapter_kind == "devin":
        pass

    if view.adapter_kind == "claude-code":
        events_path = _events_path_from_log(Path(view.log_path))
        usage = parse_cumulative_usage(events_path)

        if usage is not None:
            cost_budget = config.watchdog.cost_budget_usd
            if cost_budget is not None and cost_budget > 0:
                if usage.cost_usd is not None and usage.cost_usd > cost_budget:
                    if config.watchdog.cost_budget_action == "kill":
                        return WorkerHealth.RUNAWAY
                    else:
                        return WorkerHealth.SLOW

            token_budget = config.watchdog.token_budget
            if token_budget is not None and token_budget > 0:
                if usage.tokens is not None and usage.tokens > token_budget:
                    if config.watchdog.cost_budget_action == "kill":
                        return WorkerHealth.RUNAWAY
                    else:
                        return WorkerHealth.SLOW

    if _api_session_over_budget(view, config):
        return WorkerHealth.RUNAWAY

    return WorkerHealth.HEALTHY


def _api_session_over_budget(view: WorkerView, config: OrchestratorConfig) -> bool:
    if view.adapter_kind != "api":
        return False
    cap = config.api_worker.budget.max_usd_per_session
    if cap <= 0 or not view.provider:
        return False
    provider_cfg = config.api_worker.providers.get(view.provider)
    if provider_cfg is None:
        return False
    events_path = _events_path_from_log(Path(view.log_path))
    if not events_path.exists():
        return False
    from .api_budget import cost_usd as _api_cost_usd
    from .api_budget import usage_from_events as _api_usage_from_events
    from .claude_code import iter_claude_events

    api_usage = _api_usage_from_events(iter_claude_events(events_path))
    session_cost = _api_cost_usd(api_usage, provider_cfg)
    return session_cost > cap


def _from_session_record(record: SessionRecord, repo_key: str) -> WorkerView:
    return WorkerView(
        adapter_kind="devin",
        issue_number=record.issue_number,
        repo_key=repo_key,
        pid=record.pid,
        started_at=record.started_at,
        process_start_time=record.process_start_time,
        log_path=record.log_path,
        worktree_path=record.worktree_path,
        branch=record.branch,
        error=record.error,
        failure_kind=record.failure_kind,
        reclaimed=record.reclaimed,
        last_activity_at=record.last_activity_at,
        log_bytes=record.log_bytes,
        rate_limit_defer_until=record.rate_limit_defer_until,
        inconclusive_probe_deferred_count=record.inconclusive_probe_deferred_count,
        session_id=record.session_id,
    )


def _from_claude_record(record: ClaudeWorkerRecord, repo_key: str) -> WorkerView:
    return WorkerView(
        adapter_kind=record.adapter_kind,
        issue_number=record.issue_number,
        repo_key=repo_key,
        pid=record.pid,
        started_at=record.started_at,
        process_start_time=record.process_start_time,
        log_path=record.log_path,
        worktree_path=record.worktree_path,
        branch=record.branch,
        error=record.error,
        failure_kind=record.failure_kind,
        reclaimed=record.reclaimed,
        last_activity_at=record.last_activity_at,
        log_bytes=record.log_bytes,
        rate_limit_defer_until=record.rate_limit_defer_until,
        inconclusive_probe_deferred_count=record.inconclusive_probe_deferred_count,
        session_id=record.session_id,
        provider=record.provider,
        tool_released_at=record.tool_released_at,
    )


def iter_workers(sessions_dir: Path, *, repo_key: str = "") -> list[WorkerView]:
    workers: list[WorkerView] = []

    for record in read_session_records(sessions_dir):
        workers.append(_from_session_record(record, repo_key))

    for record in read_worker_records(sessions_dir):
        workers.append(_from_claude_record(record, repo_key))

    for record in read_worker_records(sessions_dir, adapter_kind="api"):
        workers.append(_from_claude_record(record, repo_key))

    for record in read_worker_records(sessions_dir, adapter_kind="opencode"):
        workers.append(_from_claude_record(record, repo_key))

    for record in read_worker_records(sessions_dir, adapter_kind="claude-cloud"):
        workers.append(_from_claude_record(record, repo_key))

    return workers


def _alive_review_worker_issue_numbers(sessions_dir: Path) -> set[int]:
    return _host.current().sessions.live_issue_numbers(sessions_dir)


def _log_activity_advanced(
    log_stat_result: stat_result | None,
    previous_activity_at: str | None,
) -> bool:
    if log_stat_result is None:
        return False
    if previous_activity_at is None:
        return False
    previous_mtime = _iso_to_timestamp(previous_activity_at)
    if previous_mtime is None:
        return False
    return log_stat_result.st_mtime > previous_mtime


def _iso_to_timestamp(value: str) -> float | None:
    from datetime import UTC

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    except (ValueError, TypeError):
        return None


def update_worker_log_stat(
    sessions_dir: Path,
    worker: WorkerView,
    *,
    rate_limit_defer_until: str | None = None,
    inconclusive_probe_deferred_count: int | None = None,
    tool_released_at: str | None = None,
) -> None:
    import json

    from . import worker_fate

    profile = worker_fate.profile_for(worker.adapter_kind)
    if profile is None or profile.sidecar is None:
        return
    sidecar_path = profile.sidecar.path(sessions_dir, worker.issue_number)

    if not sidecar_path.exists():
        return

    try:
        with sidecar_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, JSONDecodeError):
        return

    if not isinstance(payload, dict):
        return

    previous_activity_at = payload.get("last_activity_at")

    log_stat_result = worker.log_stat()
    if log_stat_result is None:
        payload["last_activity_at"] = None
        payload["log_bytes"] = None
    else:
        payload["last_activity_at"] = datetime.fromtimestamp(
            log_stat_result.st_mtime, tz=timezone.utc
        ).isoformat()
        payload["log_bytes"] = log_stat_result.st_size

    if rate_limit_defer_until is not None:
        payload["rate_limit_defer_until"] = rate_limit_defer_until
    else:
        activity_advanced = _log_activity_advanced(log_stat_result, previous_activity_at)
        if activity_advanced:
            payload["rate_limit_defer_until"] = None

    if inconclusive_probe_deferred_count is not None:
        payload["inconclusive_probe_deferred_count"] = inconclusive_probe_deferred_count

    if tool_released_at is not None:
        payload["tool_released_at"] = tool_released_at

    profile.sidecar.write(sidecar_path, payload)


@dataclass(frozen=True)
class IssueWorkerLiveness:
    live: bool
    reason: str
    last_activity_at: str | None
    last_activity_source: str | None
    session_started_at: str | None
    pid: int | None
    source: str


def _state_session_start_dt(issue_state: dict[str, Any]) -> datetime | None:
    start = issue_state.get("worker_process_start_time")
    if start is not None:
        try:
            return datetime.fromtimestamp(float(start), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            pass
    dispatched_at = issue_state.get("dispatched_at")
    if dispatched_at:
        parsed = _parse_started_at(str(dispatched_at))
        if parsed is not None:
            return parsed
    return None


def issue_worker_liveness(
    issue_number: int,
    issue_state: dict[str, Any],
    sessions_dir: Path,
    config: OrchestratorConfig,
    now: datetime,
) -> IssueWorkerLiveness:
    stall_minutes = config.watchdog.stall_minutes
    wall_clock_minutes = config.watchdog.wall_clock_minutes

    for w in iter_workers(sessions_dir):
        if w.issue_number != issue_number or not w.is_alive():
            continue
        probe = real_activity_probe_for(w, config, now)
        health = classify_worker_health(w, config, now, probe)
        last_activity = probe.latest_timestamp
        last_activity_iso = last_activity.isoformat() if last_activity else None
        if health is WorkerHealth.STALLED:
            return IssueWorkerLiveness(
                live=False,
                reason=(
                    f"sidecar worker pid={w.pid} alive but stalled: no real "
                    f"activity for >{stall_minutes}m (last activity: "
                    f"{last_activity_iso or 'unknown'} via "
                    f"{probe.latest_source or 'no source'})"
                ),
                last_activity_at=last_activity_iso,
                last_activity_source=probe.latest_source,
                session_started_at=w.started_at,
                pid=w.pid,
                source="sidecar",
            )
        if health is WorkerHealth.DEAD:
            return IssueWorkerLiveness(
                live=False,
                reason=(
                    f"sidecar worker pid={w.pid} classified dead (terminal marker or recycled PID)"
                ),
                last_activity_at=last_activity_iso,
                last_activity_source=probe.latest_source,
                session_started_at=w.started_at,
                pid=w.pid,
                source="sidecar",
            )
        return IssueWorkerLiveness(
            live=True,
            reason=(
                f"sidecar worker pid={w.pid} live and working "
                f"(health={health.value}; last activity: "
                f"{last_activity_iso or 'unknown'} via "
                f"{probe.latest_source or 'no source'})"
            ),
            last_activity_at=last_activity_iso,
            last_activity_source=probe.latest_source,
            session_started_at=w.started_at,
            pid=w.pid,
            source="sidecar",
        )

    worker_pid = issue_state.get("worker_pid")
    if worker_pid is None:
        return IssueWorkerLiveness(
            live=False,
            reason="no sidecar worker and no worker_pid in state",
            last_activity_at=None,
            last_activity_source=None,
            session_started_at=None,
            pid=None,
            source="none",
        )

    started_at_dt = _state_session_start_dt(issue_state)
    started_at_iso = started_at_dt.isoformat() if started_at_dt is not None else None

    if not _host.current().probe.is_alive(
        worker_pid, issue_state.get("worker_process_start_time")
    ):
        return IssueWorkerLiveness(
            live=False,
            reason=f"state worker_pid={worker_pid} is not alive",
            last_activity_at=None,
            last_activity_source=None,
            session_started_at=started_at_iso,
            pid=worker_pid,
            source="state",
        )

    probe = real_activity_for_worker(
        config.post_mortem,
        worktree_path="",
        started_at=started_at_iso or "",
        pid=worker_pid,
        now=now,
        log_path=None,
        watchdog_config=config.watchdog,
    )
    last_activity = probe.latest_timestamp
    last_activity_iso = last_activity.isoformat() if last_activity else None

    if probe.is_fresh(stall_minutes):
        return IssueWorkerLiveness(
            live=True,
            reason=(
                f"state worker_pid={worker_pid} alive and active within "
                f"{stall_minutes}m (last activity: {last_activity_iso} via "
                f"{probe.latest_source or 'no source'})"
            ),
            last_activity_at=last_activity_iso,
            last_activity_source=probe.latest_source,
            session_started_at=started_at_iso,
            pid=worker_pid,
            source="state",
        )

    if last_activity is not None:
        return IssueWorkerLiveness(
            live=False,
            reason=(
                f"state worker_pid={worker_pid} alive but wedged: no real "
                f"activity for >{stall_minutes}m (last activity: "
                f"{last_activity_iso} via {probe.latest_source or 'no source'})"
            ),
            last_activity_at=last_activity_iso,
            last_activity_source=probe.latest_source,
            session_started_at=started_at_iso,
            pid=worker_pid,
            source="state",
        )

    session_start = started_at_dt
    if session_start is not None and (now - session_start) > timedelta(minutes=wall_clock_minutes):
        age = now - session_start
        return IssueWorkerLiveness(
            live=False,
            reason=(
                f"state worker_pid={worker_pid} alive but wedged: session age "
                f"{age} exceeds wall-clock deadline {wall_clock_minutes}m and "
                f"no activity source produced a timestamp (probe inconclusive)"
            ),
            last_activity_at=None,
            last_activity_source=None,
            session_started_at=started_at_iso,
            pid=worker_pid,
            source="state",
        )

    return IssueWorkerLiveness(
        live=True,
        reason=(
            f"state worker_pid={worker_pid} alive; activity probe inconclusive "
            f"and session within wall-clock deadline {wall_clock_minutes}m -- "
            f"deferring (retry after the session ends or ages past the deadline)"
        ),
        last_activity_at=None,
        last_activity_source=None,
        session_started_at=started_at_iso,
        pid=worker_pid,
        source="state",
    )


def real_activity_probe_for(
    view: WorkerView, config: OrchestratorConfig, now: datetime
) -> RealActivityProbe:
    return real_activity_for_worker(
        config.post_mortem,
        view.worktree_path,
        view.started_at,
        view.pid,
        now,
        view.log_path,
        config.watchdog,
        worker_kind=view.adapter_kind,
    )


__all__ = [
    "WorkerHealth",
    "UsageSnapshot",
    "WorkerView",
    "IssueWorkerLiveness",
    "classify_worker_health",
    "issue_worker_liveness",
    "iter_workers",
    "parse_cumulative_usage",
    "real_activity_probe_for",
    "update_worker_log_stat",
    "_log_is_stalled_at_shim",
]
