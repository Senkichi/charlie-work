"""Adapter-agnostic worker abstraction for unified fleet supervision.

This module provides a unified view of worker sessions across all adapters
(devin-shell, claude-code, and future adapters). It collapses the duplicated
adapter-iteration loops in workflow.py into a single abstraction point.
"""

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

# Shim marker that indicates successful infra materialization (issue #221)
# Workers that hang at this line are detected as launch_stalled
_SHIM_MARKER = "[shim] .devin infra materialized"

# Issue #2767: minutes an opencode log may sit silent after an unrecovered
# provider stream error before the worker is killed early (a retry sleep that
# is not coming back is otherwise indistinguishable from a live session until
# stall_minutes).
OPENCODE_STREAM_ERROR_QUIET_MINUTES = 5


def _log_has_shim_marker(log_path: Path) -> bool:
    """Check if a log file contains the shim marker line.

    Returns True if the marker is found in the log, False otherwise.
    This is used to detect whether a worker has progressed past the
    initial shim materialization phase (issue #221).

    Args:
        log_path: Path to the worker's log file

    Returns:
        True if the shim marker is found, False otherwise
    """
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
    """Check if a log is stalled at the shim marker (issue #221).

    A log is considered stalled at shim if:
    1. The shim marker is present in the log
    2. The log file has not been modified within the grace period
    3. The log is small (<= 1KB) - indicating no real progress
    4. Independent real-session activity (sessions.db, per-PID Devin log, or
       Claude Code events.jsonl) is also quiet past the grace period, and the
       probe was conclusive (see below)

    This detects workers that hang immediately after shim materialization
    with error:null, alive PID, and frozen logs, while avoiding false
    positives for shim-wrapped workers whose real activity lives outside
    the sidecar log (issue #280).

    Args:
        log_path: Path to the worker's log file
        grace_minutes: Grace period in minutes to allow for shim materialization
        now: Current datetime for staleness calculation
        real_activity_probe: Optional corroboration probe from real-session
            activity sources. When fresh, the sidecar stall is ignored. When
            inconclusive (``_real_activity_is_inconclusive`` — every source
            errored, or every source is error-free but no-match-yet), the
            stall verdict is also deferred rather than failing open (issue
            #307): this call site is reached only for a CONFIRMED-ALIVE
            worker and its True return drives an immediate process kill.

    Returns:
        True if the log is stalled at shim and real activity is quiet and
        conclusive, False otherwise
    """
    from datetime import UTC

    if not log_path.exists():
        return False

    try:
        log_stat = log_path.stat()
        log_mtime = datetime.fromtimestamp(log_stat.st_mtime, tz=UTC)
        log_size = log_stat.st_size

        # Check if log is small (frozen at shim marker, typically ~424-425 bytes)
        if log_size > 1024:  # More than 1KB means likely made progress
            return False

        # Check if log has shim marker
        if not _log_has_shim_marker(log_path):
            return False

        # Check if log is stale (no modification within grace period)
        age = now - log_mtime
        if age <= timedelta(minutes=grace_minutes):
            return False

        # Corroborate against real-session activity before declaring a stall
        if real_activity_probe is not None and real_activity_probe.is_fresh(grace_minutes):
            return False
        elif _real_activity_is_inconclusive(real_activity_probe):
            # Probe was consulted but produced no timestamp evidence either way
            # (issue #307: same single enforcement point as classify_worker_health's
            # Signal 3). That is insufficient evidence to kill a CONFIRMED-ALIVE
            # worker; defer rather than fail open to a stall verdict.
            return False

        return True
    except OSError:
        return False


class WorkerHealth(Enum):
    """Health status of a worker session.

    This enum provides a closed set of health states that the supervisor can use
    to classify worker sessions. It unifies liveness, staleness, and terminal-marker
    signals into a single classification point.

    Signal → verdict, first-to-fire-wins order:
    1. liveness → DEAD (unless a fresh probe vetoes, or an inconclusive probe
       defers up to the configured cap)
    2. terminal marker → DEAD (unconditional; overrides a fresh probe)
    2.5. provider account suspension (api only) → DEAD (issue #1342)
    3. progress staleness → STALLED (unless a fresh or inconclusive probe vetoes it)
    4. wall-clock deadline → SLOW (or RUNAWAY if wall_clock_kill=True)
    5. loop/no-progress (Claude Code only) → SLOW (or RUNAWAY if loop_kill=True, capped at SLOW for Devin)
    6. cost/token budget (Claude Code only) → SLOW (or RUNAWAY if cost_budget_action="kill")
    6.5. in-flight api per-session budget (api only) → RUNAWAY (issue #484)
    7. (none of the above) → HEALTHY

    HEALTHY, STALLED, DEAD, SLOW, and RUNAWAY are all assigned by
    ``classify_worker_health`` (see the table above). ORPHANED is the only
    member never returned by it: it is reserved for B6a (sidecar dead/non-live
    but a process still references the worktree).
    """

    HEALTHY = "healthy"
    SLOW = "slow"  # Warn-mode wall-clock/loop/cost tripwires (signals 4-6)
    STALLED = "stalled"
    RUNAWAY = "runaway"  # Kill-mode wall-clock/loop/cost tripwires and api budget (signals 4-6.5)
    DEAD = "dead"
    ORPHANED = "orphaned"  # Reserved for B6a (sidecar dead/non-live but process still references worktree)


@dataclass(frozen=True)
class UsageSnapshot:
    """Cumulative usage metrics parsed from Claude Code's events.jsonl.

    This frozen dataclass holds the latest cumulative tokens and cost_usd
    values extracted from the events.jsonl file.
    """

    tokens: int | None = None
    cost_usd: float | None = None


def parse_cumulative_usage(events_path: Path) -> UsageSnapshot | None:
    """Read issue-<n>.events.jsonl and return cumulative tokens/cost.

    Returns None if the file doesn't exist (Devin sessions, or a Claude
    session that hasn't emitted a usage event yet) — absence is NOT an
    error and must never be treated as unhealthy.

    Malformed or partial trailing JSON lines (a worker killed mid-write)
    are skipped, not raised — same defensive posture as state.load_state's
    corrupt-file handling.

    Args:
        events_path: Path to the events.jsonl file

    Returns:
        UsageSnapshot with cumulative tokens/cost, or None if file doesn't exist
    """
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
                    # Skip malformed lines (including partial trailing lines)
                    continue

                if not isinstance(event, dict):
                    continue

                # Extract cumulative usage fields (take last-seen value)
                if "tokens" in event and isinstance(event["tokens"], int):
                    tokens = event["tokens"]
                if "cost_usd" in event and isinstance(event["cost_usd"], (int, float)):
                    cost_usd = float(event["cost_usd"])

    except OSError:
        # File read error - treat as no usage data
        return None

    # If we parsed no usage data, return None
    if tokens is None and cost_usd is None:
        return None

    return UsageSnapshot(tokens=tokens, cost_usd=cost_usd)


@dataclass(frozen=True)
class WorkerView:
    """Adapter-agnostic view of a worker session.

    This frozen dataclass provides a unified shape for worker records across
    all adapters, enabling single-loop iteration over the entire fleet without
    duplicating devin-shell/claude-code-specific code.
    """

    adapter_kind: str  # "devin" | "claude-code"
    issue_number: int
    repo_key: (
        str  # required — cross-repo disambiguation (fleet work); "" for single-repo callers today
    )
    pid: int | None
    started_at: str
    process_start_time: float | None
    log_path: str
    worktree_path: str
    error: str | None
    failure_kind: str | None
    reclaimed: str | None
    branch: str = ""
    last_activity_at: str | None = None  # ISO timestamp from log_path.stat().st_mtime
    log_bytes: int | None = None  # log_path.stat().st_size
    rate_limit_defer_until: str | None = (
        None  # ISO timestamp when the stall kill is deferred (issue #247)
    )
    inconclusive_probe_deferred_count: int = 0  # Signal-1 deferral counter (issue #338)
    session_id: str | None = None  # unique session id for worktree writer marker (issue #400)
    provider: str = ""  # api provider name (issue #484); empty for non-api adapters
    tool_released_at: str | None = None  # stalled-lane pipe-holder release stamp (issue #2794)

    def is_alive(self) -> bool:
        """Check whether the process behind this worker is still running.

        Delegates to ``worker_fate.is_alive`` -- the single liveness seam --
        for every adapter that has a fate profile. An unknown adapter kind is
        conservatively treated as dead. ``worker_fate`` imports this module at
        module level, so the import here must stay lazy; the call goes through
        the module attribute so a patch on ``charlie_work.worker_fate.is_alive``
        reaches it.
        """
        from . import worker_fate

        if worker_fate.profile_for(self.adapter_kind) is None:
            return False
        return worker_fate.is_alive(self.pid, self.process_start_time)

    def log_stat(self) -> stat_result | None:
        """Stat() the log_path, swallow OSError -> None.

        Returns the os.stat_result for the log file if it exists and is accessible,
        None otherwise. This is useful for checking log file mtime for stall detection.
        """
        try:
            return Path(self.log_path).stat()
        except OSError:
            return None

    def _remove_writer_marker(self) -> None:
        """Remove this worker's in-worktree writer marker when the sidecar is reaped.

        Uses ``session_id`` to avoid wiping an unrelated operator-claim marker.
        """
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
        """Delete the sidecar file for this worker to prevent phantom sessions.

        Asks the adapter's fate profile where the sidecar lives (issue #3092).
        Best-effort cleanup: OSError is swallowed to avoid failing the entire dead-session
        classification loop if a single unlink fails (the sidecar will be reaped on the
        next cycle). Also removes the in-worktree writer marker when it matches this
        worker's session id.

        This is called after a session is detected as dead and classified to prevent
        phantom sessions from PID recycling (issue #113).

        For ``adapter_kind == "api"`` (issue #480), when ``api_config`` and
        ``state_dir`` are supplied, the session's spend is settled into the
        api-budget ledger BEFORE the sidecar is unlinked (so the sidecar's
        provider field can still be read). Settlement is best-effort accounting:
        any failure is logged and swallowed so it can never break the reap.
        Callers without api context (legacy callers, tests, review-lane reaps)
        omit the kwargs and skip settlement — the unlink still happens.

        For ``adapter_kind == "claude-cloud"`` the reap also starts the release of
        a session that never finished. ``write_gate``, when given, carries the
        ``cloud_session_release_started`` event; without it the release starts and
        no event is written.
        """
        # Lazy: ``worker_fate`` imports this module at module level (see is_alive).
        from . import worker_fate

        profile = worker_fate.profile_for(self.adapter_kind)
        if profile is None or profile.sidecar is None:
            # Unknown adapter kind, or one that writes no sidecar - nothing to reap
            return
        sidecar_path = profile.sidecar.path(sessions_dir, self.issue_number)
        # Best-effort spend settlement before the sidecar is unlinked (issue #480).
        if self.adapter_kind == "api" and api_config is not None and state_dir is not None:
            self._settle_api_budget(sidecar_path, api_config, state_dir)
        # The sidecar holds the release command, so it is read before the unlink below.
        self._release_cloud_session(sidecar_path, sessions_dir, write_gate)

        try:
            sidecar_path.unlink(missing_ok=True)
        except OSError:
            # Best-effort cleanup - don't fail if unlink fails
            pass
        if self.adapter_kind == "opencode":
            # The per-worker opencode data dir (db, transcripts) dies with it.
            from .opencode_log import opencode_data_dir

            shutil.rmtree(opencode_data_dir(sessions_dir, self.issue_number), ignore_errors=True)

        self._remove_writer_marker()

    def _release_cloud_session(
        self, sidecar_path: Path, sessions_dir: Path, write_gate: "WriteGate | None"
    ) -> None:
        """Start the release of a claude-cloud worker's session, then return at once.

        A watcher reaped before its session finished leaves that session
        running; the release process stops it. Starting it is best-effort,
        import included: a failure is logged and swallowed so it can never
        break the reap.
        """
        try:
            # Lazy: keeps the cloud launcher out of this module's import-time dependencies.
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
        """Best-effort spend settlement for an api worker session (issue #480).

        Reads the sidecar for the provider name, parses the session's
        events.jsonl for token usage (via the shared ``iter_claude_events``
        primitive), computes USD from the provider's configured pricing, and
        atomically settles the entry into the api-budget ledger. Never raises
        — settlement is accounting, not enforcement, and must not break the
        sidecar reap that prevents phantom sessions.
        """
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
                # No pricing for the resolved provider → cannot compute cost.
                # Skip settlement rather than recording a zero-cost entry that
                # would understate spend. Logged so the drop is visible (a
                # silent accounting gap is inconsistent with the ledger's
                # "accounting data is never silently destroyed" guarantee).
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
            # Locked read-modify-write: load→settle→save happens inside
            # advisory_file_lock so concurrent reaps of different api sessions
            # cannot lose a settlement (issue #480 review — same lost-update
            # hazard state_lock closes for state.json). Lock-contention skips
            # as a value (logged inside settle_session_to_disk); the reap still
            # completes below.
            settle_session_to_disk(ledger_path(state_dir), entry)
        except Exception:
            logger.warning(
                "api budget settlement failed for issue %s; reap continues",
                self.issue_number,
                exc_info=True,
            )

    def runtime_seconds(self) -> float:
        """Calculate runtime in seconds from started_at to now.

        Returns the elapsed time since the worker started. If started_at is invalid
        or cannot be parsed, returns 0.0.
        """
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
    """Return True when the probe shows real-session activity within the stall window.

    A fresh real-activity signal from any source (sessions.db, per-PID Devin log,
    Claude Code events.jsonl, or worktree file mtimes) is enough to veto an
    immediate DEAD/STALLED verdict. Sources with their own threshold (e.g.
    worktree file mtimes) override the default ``stall_minutes``.
    """
    if probe is None:
        return False
    return probe.is_fresh(stall_minutes)


def _real_activity_is_inconclusive(probe: RealActivityProbe | None) -> bool:
    """Return True when the probe produced no timestamp evidence either way.

    This is the single enforcement point for "insufficient evidence to kill",
    shared by both classify_worker_health's Signal 3 and
    ``_log_is_stalled_at_shim`` (issue #307). It covers both inconclusive
    shapes by keying off ``probe.latest_timestamp`` (computed once in
    ``RealActivityProbe.__post_init__``):

    1. every source errored (e.g. sessions.db schema drift, no per-PID log)
    2. every source returned no error but also no timestamp match yet (e.g.
       a young devin-shell session within the launch-stall grace period
       whose sessions.db row hasn't landed)

    Neither shape is evidence the worker is actually dead/stalled, so callers
    should defer the verdict rather than fail open to DEAD/STALLED.
    """
    if probe is None or not probe.sources:
        return False
    return probe.latest_timestamp is None


def _next_inconclusive_probe_deferred_count(
    view: WorkerView,
    probe: RealActivityProbe | None,
    health: WorkerHealth,
) -> int:
    """Compute the next sidecar value for Signal-1's inconclusive-probe deferral counter.

    The counter advances only when a dead worker is classified as HEALTHY because
    the real-activity probe was inconclusive and the escalation cap had not yet
    been reached. It is reset to 0 whenever the worker is alive, the probe becomes
    conclusive, or the cap trips and the worker is reaped as DEAD.
    """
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
    """Return True only when a worker session is confirmed dead.

    This is the single enforcement point for "a session is dead only after N
    inconclusive probes" (issue #755).  It owns the Signal-1 inconclusive-probe
    deferral counter: it computes, increments, and persists the counter on the
    sidecar when the caller asks for it.

    * A worker whose process is alive is not dead.
    * A worker with no recorded PID and a launch error is terminal by construction
      (issue #266); it is confirmed dead without a probe.
    * A worker with no recorded PID and no launch error has no process to probe,
      so it is also confirmed dead without a grace period.
    * A worker with a PID that is not alive is corroborated via
      ``classify_worker_health`` and ``max_inconclusive_probe_deferrals``.
      An inconclusive real-activity probe defers the verdict up to the cap;
      a fresh or conclusive probe vetoes it.
    """
    if view.is_alive():
        return False

    # No recorded process (or a launch-failure sidecar) is not a liveness-probe
    # failure; there is nothing to defer.
    if view.pid is None or view.pid <= 0:
        update_worker_log_stat(sessions_dir, view)
        return True

    probe = real_activity_probe_for(view, config, now)
    health = classify_worker_health(view, config, now, probe)

    # Issue #343 Finding 2 + #426: persist the deferral counter for this worker.
    # The loop may ask us not to double-write for error-free workers because the
    # stall lane already advanced the counter in the same pass, but sidecars with
    # an error string have no other writer so their counter must always persist.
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
    """Classify a worker's health based on liveness, staleness, and terminal markers.

    This is a pure function that takes a pre-fetched WorkerView and config and returns
    a WorkerHealth enum. It performs no I/O beyond what WorkerView.log_stat() already
    captured this pass, and has no side effects.

    Signal → verdict, first-to-fire-wins order:
    1. liveness → DEAD (unless a fresh real-session activity signal vetoes it,
       or an inconclusive probe defers up to ``max_inconclusive_probe_deferrals``)
    2. terminal marker → DEAD (unconditional; overrides a fresh probe)
    2.5. provider account suspension (api only) → DEAD (issue #1342)
    3. progress staleness → STALLED (unless a fresh or inconclusive probe vetoes it)
    4. wall-clock deadline → SLOW (or RUNAWAY if wall_clock_kill=True)
    5. loop/no-progress (Claude Code only) → SLOW (or RUNAWAY if loop_kill=True, capped at SLOW for Devin)
    6. cost/token budget (Claude Code only) → SLOW (or RUNAWAY if cost_budget_action="kill")
    6.5. in-flight api per-session budget (api only) → RUNAWAY (issue #484)
    7. (none of the above) → HEALTHY

    Signals 1 and 3 are corroborated against ``real_activity_probe`` (issues #280,
    #301, #307, #338). If the tracked process is gone or the sidecar log is stale,
    but any real-session activity source (sessions.db, per-PID Devin log, or Claude
    Code events.jsonl) is fresh, the worker is not classified as DEAD/STALLED this
    pass. If the probe was consulted but every source errored, it is treated as
    inconclusive and the verdict is deferred rather than failing open to STALLED.
    Signal 1 uses the same single enforcement point as Signal 3 but also applies an
    escalation cap so a genuinely-dead worker with a permanently-broken probe is
    still reaped after ``max_inconclusive_probe_deferrals`` deferred passes (issue
    #338). Signal 2 (terminal error markers) bypasses corroboration and still
    returns DEAD immediately.

    Args:
        view: WorkerView with pre-fetched worker state (pid, process_start_time, log_path, ...)
        config: OrchestratorConfig containing watchdog settings
        now: Current datetime for staleness calculation
        real_activity_probe: Optional pre-fetched real-session activity probe.
            When fresh, it overrides a stale sidecar log mtime or a missing process.

    Returns:
        WorkerHealth enum member indicating the worker's health status
    """
    from datetime import UTC, timedelta

    started_at = _parse_started_at(view.started_at)

    # Signal 1: liveness
    if not view.is_alive():
        # Issue #307: a process that just exited normally (e.g., after publishing a PR)
        # can still have a fresh real-session activity signal. Defer the DEAD verdict
        # for one pass instead of reaping it as a stall.
        if _real_activity_is_fresh(real_activity_probe, config.watchdog.stall_minutes):
            pass
        elif _real_activity_is_inconclusive(real_activity_probe):
            # Issue #338: an inconclusive probe is not evidence the worker is dead.
            # Defer the DEAD verdict, but only up to the configured cap so a
            # genuinely-dead worker with a permanently-broken probe is still reaped.
            if (
                view.inconclusive_probe_deferred_count
                < config.watchdog.max_inconclusive_probe_deferrals
            ):
                pass
            else:
                return WorkerHealth.DEAD
        else:
            return WorkerHealth.DEAD

    # Signal 2: terminal marker
    log_path = Path(view.log_path)
    terminal_error_markers = config.watchdog.terminal_error_markers

    # Check for terminal error markers in the log
    has_terminal_error = False
    # Signal 2.5: provider account suspension (api only, issue #1342). A
    # suspended provider account returns a terminal billing failure that the
    # Claude Code CLI retries as a transient rate-limit, so the worker stays
    # alive but stuck in backoff for stall_minutes. Detect the suspension
    # signature in the log TAIL (not just the last line — the CLI logs retry
    # attempts after the suspension message) and kill the worker immediately
    # so the session ends within one supervision pass. Terminal like Signal 2
    # — overrides a fresh probe.
    #
    # The match is structurally anchored (``_provider_suspension_in_tail``):
    # the billing phrase must co-occur on the same log line with an HTTP 402
    # status or a CLI ``Error:``/``API Error:`` prefix, so a live worker that
    # merely quotes or reviews the trigger phrase in prose/code is NOT killed
    # (PR #1426 round-2 review).
    has_provider_suspension = False
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        lines = log_text.splitlines()
        if lines:
            last_log_line = lines[-1].strip()
            # Issue #2814: with the stream-json tee (now the default for
            # claude-code workers), the log's last line is routinely a JSON
            # event. The markers are CLI-fatal signatures; a ``tool_result``
            # (or an assistant turn) that *quotes* one is the worker
            # observing an error, not the CLI dying — so a stream-json event
            # line never trips this scan. A plain (non-JSON) last line —
            # merged stderr, or a non-tee plain-text log — keeps the
            # anchored substring scan unchanged. Cf.
            # ``failure_classifier._stream_json_emission_anchor`` for the
            # same shape rule in the post-exit classifier.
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
            # opencode: a usage-limited provider makes opencode sleep out
            # retry-after (hours) behind one logged ERROR record. Kill on the
            # first quota record so the dead reap classifies quota_exhausted and
            # restricts the chain entry within one pass, instead of ~37 min of
            # stall + rate-limit defer while every failover launches onto the
            # same exhausted account. Only the profile's digest (opencode's own
            # provider-error records since the last progress event) is matched,
            # never tool output; transient 429s are left to opencode's retry.
            from . import worker_fate
            from .throttle_signatures import match_quota_tail

            profile = worker_fate.profile_for(view.adapter_kind)
            if profile is not None and profile.log_digest is not None:
                digest = profile.log_digest(log_text)
                if digest and (
                    match_quota_tail(digest, config.runtime.quota_error_markers)
                    # Issue #2767: a non-quota stream error with no subsequent
                    # progress event leaves opencode hung silent -- kill once
                    # the log has been quiet past the stream-error window,
                    # instead of waiting for stall_minutes.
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

    # Signal 3: progress staleness
    log_stat = view.log_stat()
    if log_stat is not None:
        log_mtime = datetime.fromtimestamp(log_stat.st_mtime, tz=UTC)
        age = now - log_mtime
        is_stalled_by_mtime = age > timedelta(minutes=config.watchdog.stall_minutes)

        if is_stalled_by_mtime:
            # Corroborate against real-session activity before killing (issues #280, #307)
            if _real_activity_is_fresh(real_activity_probe, config.watchdog.stall_minutes):
                # Sidecar log is frozen but the real session is still moving
                pass
            elif _real_activity_is_inconclusive(real_activity_probe):
                # Probe was consulted but produced no timestamp evidence either
                # way (all sources errored, or all sources are error-free but
                # no-match-yet). That is insufficient evidence to kill; defer
                # rather than fail open to STALLED.
                pass
            else:
                return WorkerHealth.STALLED

    # Signal 4: wall-clock deadline (both adapters)
    if started_at is not None:
        wall_clock_age = now - started_at
        if wall_clock_age > timedelta(minutes=config.watchdog.wall_clock_minutes):
            return WorkerHealth.RUNAWAY if config.watchdog.wall_clock_kill else WorkerHealth.SLOW

    # Signal 5: loop/no-progress detection (Claude Code only)
    if view.adapter_kind == "claude-code":
        # Check for events.jsonl file (sibling to log_path)
        events_path = _events_path_from_log(log_path)
        if events_path.exists():
            last_tool_call_at = last_tool_call_timestamp(events_path)
            log_stat = view.log_stat()
            if log_stat is not None:
                log_mtime = datetime.fromtimestamp(log_stat.st_mtime, tz=UTC)
                log_still_advancing = (now - log_mtime) < timedelta(
                    minutes=config.watchdog.stall_minutes
                )

                # Calculate time since last tool call (or since start if never seen)
                if last_tool_call_at is not None or started_at is not None:
                    no_new_tool_call_for = now - (last_tool_call_at or started_at)

                    # Trip if log is advancing but no tool calls for 2 * stall_minutes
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
        # Devin has no structured event stream - this tripwire caps at SLOW
        # regardless of config, to avoid killing chatty-but-healthy patterns
        # (this is the single-point-of-enforcement for the Devin hard cap)
        pass

    # Signal 6: cost/token budget tripwire (issue #163)
    # Only applies to Claude Code workers (has events.jsonl file)
    # Devin sessions have no structured usage stream, so absence is never unhealthy
    if view.adapter_kind == "claude-code":
        events_path = _events_path_from_log(Path(view.log_path))
        usage = parse_cumulative_usage(events_path)

        if usage is not None:
            # Check cost budget
            cost_budget = config.watchdog.cost_budget_usd
            if cost_budget is not None and cost_budget > 0:
                if usage.cost_usd is not None and usage.cost_usd > cost_budget:
                    # Budget exceeded - return SLOW (warn) or RUNAWAY (kill)
                    if config.watchdog.cost_budget_action == "kill":
                        return WorkerHealth.RUNAWAY
                    else:
                        return WorkerHealth.SLOW

            # Check token budget
            token_budget = config.watchdog.token_budget
            if token_budget is not None and token_budget > 0:
                if usage.tokens is not None and usage.tokens > token_budget:
                    # Budget exceeded - return SLOW (warn) or RUNAWAY (kill)
                    if config.watchdog.cost_budget_action == "kill":
                        return WorkerHealth.RUNAWAY
                    else:
                        return WorkerHealth.SLOW

    # Signal 6.5: in-flight api per-session budget kill (issue #484)
    # Only applies to api workers. Claude Code's self-reported cost_usd (Signal
    # 6) is WRONG against non-Anthropic endpoints, so api cost is derived from
    # token usage times the configured provider pricing via api_budget. When
    # ``max_usd_per_session`` is 0/unset the check is entirely dormant
    # (calibration window): no cost computation side effects beyond what the
    # ledger already does at settlement. Non-api workers are never
    # budget-evaluated here.
    if _api_session_over_budget(view, config):
        return WorkerHealth.RUNAWAY

    # Signal 7: (none of the above)
    return WorkerHealth.HEALTHY


def _api_session_over_budget(view: WorkerView, config: OrchestratorConfig) -> bool:
    """Return True when an api worker's accumulated cost exceeds the per-session cap.

    Pure check (no side effects beyond reading the session's events.jsonl):
    accumulates token usage via ``api_budget.usage_from_events`` over the
    session's events.jsonl and computes USD via ``api_budget.cost_usd`` with
    the active provider's configured pricing. Returns False (dormant) when:

    * the worker is not ``adapter_kind == "api"`` (non-api workers are never
      budget-evaluated — issue #484 acceptance criterion),
    * ``max_usd_per_session`` is 0/unset (calibration window — the check is
      entirely dormant with no cost computation side effects beyond what the
      ledger already does at settlement),
    * the worker has no resolved provider name, or the provider is not in the
      registry (no pricing → cannot compute cost),
    * the events.jsonl file does not exist yet (a young session that has not
      emitted any usage).

    Shared by ``classify_worker_health`` (Signal 6.5) and the supervision
    path's budget-kill block so the cost computation is implemented once.
    """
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
    """Convert a SessionRecord to a WorkerView."""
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
    """Convert a ClaudeWorkerRecord to a WorkerView.

    The record's own ``adapter_kind`` is honored so ``issue-<n>.api.json``
    sidecars (written by the api adapter, which delegates to
    ``launch_claude_worker`` with ``adapter_kind="api"``) surface as
    ``adapter_kind == "api"`` rather than being mis-tagged ``claude-code``.
    Plain claude-code records carry ``adapter_kind == "claude-code"``.
    """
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
    """Read every devin-shell + claude-code sidecar in sessions_dir and return
    a unified, adapter-tagged list of WorkerView.

    Malformed sidecars are skipped (matches the existing read_session_records/
    read_worker_records contract) — never raises.

    Args:
        sessions_dir: Directory containing session sidecar files
        repo_key: Cross-repo disambiguation key (empty string for single-repo)

    Returns:
        List of WorkerView objects, one per valid sidecar file
    """
    workers: list[WorkerView] = []

    # Read devin-shell sidecars
    for record in read_session_records(sessions_dir):
        workers.append(_from_session_record(record, repo_key))

    # Read claude-code sidecars
    for record in read_worker_records(sessions_dir):
        workers.append(_from_claude_record(record, repo_key))

    # Read api-worker sidecars (issue-<n>.api.json). The api adapter delegates
    # to launch_claude_worker with adapter_kind="api", so the records are
    # ClaudeWorkerRecord instances surfaced via the #476 record reader.
    for record in read_worker_records(sessions_dir, adapter_kind="api"):
        workers.append(_from_claude_record(record, repo_key))

    # Read opencode-worker sidecars (issue-<n>.opencode.json): same
    # ClaudeWorkerRecord shape, written by launch_claude_worker for the
    # opencode harness (opencode_worker.launch_opencode_worker).
    for record in read_worker_records(sessions_dir, adapter_kind="opencode"):
        workers.append(_from_claude_record(record, repo_key))

    # Read claude-cloud sidecars (issue-<n>.cloud.json): the same
    # ClaudeWorkerRecord shape, written for the watcher process.
    for record in read_worker_records(sessions_dir, adapter_kind="claude-cloud"):
        workers.append(_from_claude_record(record, repo_key))

    return workers


def _alive_review_worker_issue_numbers(sessions_dir: Path) -> set[int]:
    """Return the set of PR/issue numbers whose reviewer sidecar is still alive.

    This is the single source of truth for liveness-exempt reap decisions
    across workflow.py's review-dispatch sweeps and reconcile.py's drift
    fixers. A PR whose reviewer process has not exited is deferred until a
    later pass, so its isolated review checkout is not torn down mid-session.
    """
    return _host.current().sessions.live_issue_numbers(sessions_dir)


def _log_activity_advanced(
    log_stat_result: stat_result | None,
    previous_activity_at: str | None,
) -> bool:
    """Return True if the log has advanced since the previous stored stat.

    A log advances when the log file is accessible and its mtime is newer than
    the previous stored mtime. The first successful stat after launch
    (previous_activity_at is None) is treated as the baseline, not an advance.
    """
    if log_stat_result is None:
        return False
    if previous_activity_at is None:
        return False
    previous_mtime = _iso_to_timestamp(previous_activity_at)
    if previous_mtime is None:
        return False
    return log_stat_result.st_mtime > previous_mtime


def _iso_to_timestamp(value: str) -> float | None:
    """Parse an ISO timestamp (Z or +HH:MM) into a Unix timestamp."""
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
    """Update last_activity_at and log_bytes fields on a worker's sidecar.

    This reads the current sidecar, updates the log stat fields from a fresh
    stat() of the log file, and writes back atomically. This is called during
    passes over live workers to keep progress signals fresh.

    If the log has advanced (new mtime or larger size) and no new
    rate_limit_defer_until is being set, any previously stored defer deadline
    is cleared because the worker has resumed activity.

    Args:
        sessions_dir: Directory containing session sidecar files
        worker: WorkerView to update (must have valid log_path)
        rate_limit_defer_until: Optional new defer deadline to persist on the
            sidecar. When provided, the defer field is set and not cleared.
        inconclusive_probe_deferred_count: Optional new Signal-1 deferral counter
            to persist on the sidecar (issue #338).
        tool_released_at: Optional ISO stamp of the stalled lane's pipe-holder
            release (issue #2794). Only the opencode profile asks for that
            release, so in practice only its ``ClaudeWorkerRecord`` sidecar
            carries the field.
    """
    import json

    # Lazy: ``worker_fate`` imports this module at module level (see is_alive).
    from . import worker_fate

    profile = worker_fate.profile_for(worker.adapter_kind)
    if profile is None or profile.sidecar is None:
        # Unknown adapter kind, or one that writes no sidecar - nothing to update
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

    # Preserve the previously stored values so we can detect new log activity.
    previous_activity_at = payload.get("last_activity_at")

    # Stat the log file
    log_stat_result = worker.log_stat()
    if log_stat_result is None:
        # Log file doesn't exist or is inaccessible - clear the fields
        payload["last_activity_at"] = None
        payload["log_bytes"] = None
    else:
        # Update with fresh stat data
        payload["last_activity_at"] = datetime.fromtimestamp(
            log_stat_result.st_mtime, tz=timezone.utc
        ).isoformat()
        payload["log_bytes"] = log_stat_result.st_size

    if rate_limit_defer_until is not None:
        # Caller is explicitly setting a new defer deadline.
        payload["rate_limit_defer_until"] = rate_limit_defer_until
    else:
        # If the log has advanced, the worker is no longer stalled; clear the
        # defer deadline. Otherwise keep it level-triggered for the next pass.
        activity_advanced = _log_activity_advanced(log_stat_result, previous_activity_at)
        if activity_advanced:
            payload["rate_limit_defer_until"] = None

    if inconclusive_probe_deferred_count is not None:
        payload["inconclusive_probe_deferred_count"] = inconclusive_probe_deferred_count

    if tool_released_at is not None:
        payload["tool_released_at"] = tool_released_at

    # Write back atomically using the adapter's own helper
    profile.sidecar.write(sidecar_path, payload)


@dataclass(frozen=True)
class IssueWorkerLiveness:
    """Verdict on whether an issue's worker session is genuinely live.

    Unifies the sidecar-based and state.json-based liveness authorities so they
    cannot drift apart (issue #625). A worker whose PID is alive but whose
    session has shown no real activity for longer than the watchdog stall
    window is reported as wedged (``live=False``), not live -- regardless of
    whether it was surfaced by a sidecar or by state.json's ``worker_pid``.
    This is the same standard the watchdog applies via Signal 3
    (``classify_worker_health``); before this predicate existed, the state-side
    check asked only "is the PID alive?" with no staleness bound, so a worker
    that finished its work but never exited held its slot forever and blocked
    ``charlie unescalate`` indefinitely.

    The diagnostic fields (``last_activity_at``, ``last_activity_source``,
    ``session_started_at``, ``pid``, ``source``) let callers decline with a
    diagnosable message instead of a bare "has a live worker session".
    """

    live: bool
    reason: str
    last_activity_at: str | None
    last_activity_source: str | None
    session_started_at: str | None
    pid: int | None
    source: str  # "sidecar" | "state" | "none"


def _state_session_start_dt(issue_state: dict[str, Any]) -> datetime | None:
    """Resolve the wall-clock start time of a state-recorded worker session.

    Prefers ``worker_process_start_time`` (epoch seconds, the process identity
    fingerprint) and falls back to ``dispatched_at`` (ISO 8601). Returns None
    when neither is present or parseable.
    """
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
    """Single authority for "is this issue's worker genuinely live?"

    Routes both the sidecar-based check (``iter_workers`` + ``is_alive``) and
    the state.json-based check (``worker_pid`` + ``is_pid_alive``) through one
    predicate so the criteria cannot drift apart (issue #625, direction 1).
    A PID that is alive is necessary but no longer sufficient: the session
    must also show real activity within the watchdog stall window
    (``watchdog.stall_minutes``), the same standard ``classify_worker_health``
    applies via Signal 3. An alive-but-silent session is reported as wedged
    (``live=False``), which is the minimum viable fix for the alive-but-finished
    wedge that blocked ``charlie unescalate`` forever (issue #625, direction 2).

    When the state-side probe is inconclusive (every activity source errored
    or produced no timestamp -- e.g. the per-PID Devin log was reaped alongside
    the sidecar), the wall-clock deadline (``watchdog.wall_clock_minutes``,
    Signal 4) bounds the session instead. Within that window the verdict
    defers to ``live=True`` so a young session that simply has not landed in
    sessions.db yet is not reaped; past it, the session is wedged.

    Args:
        issue_number: Issue to inspect.
        issue_state: The issue's ``state["issues"][n]`` entry (may be empty).
        sessions_dir: Directory containing worker sidecar files.
        config: Orchestrator config (watchdog thresholds, post_mortem db path).
        now: Current datetime for staleness/age calculations.

    Returns:
        An ``IssueWorkerLiveness`` verdict; ``live`` is the decision and the
        remaining fields make a refusal diagnosable (issue #625, direction 4).
    """
    stall_minutes = config.watchdog.stall_minutes
    wall_clock_minutes = config.watchdog.wall_clock_minutes

    # --- Source 1: sidecar workers -------------------------------------------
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
        # HEALTHY / SLOW / RUNAWAY: still working -> genuinely live.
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

    # --- Source 2: state.json worker_pid -------------------------------------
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

    # PID alive: bound it with the same staleness standard the watchdog applies
    # (Signal 3). Build a real-activity probe from the state-side data we have
    # (pid + dispatched_at). worktree_path/log_path are absent so sessions.db
    # and events.jsonl sources will not match, but the per-PID Devin log source
    # is keyed on pid alone and is the signal that surfaces a wedged-but-alive
    # session even when the sidecar has been reaped (the exact #625 scenario).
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

    # Probe not fresh. Distinguish conclusive-stale (we have a timestamp, it
    # is just old) from inconclusive (every source errored / no match).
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

    # Inconclusive probe: no activity source produced a timestamp. Fall back
    # to the wall-clock deadline (the watchdog's Signal 4) so a wedged worker
    # whose per-PID log was reaped is still bounded. Within the wall-clock
    # window we defer (live=True) -- a young session that simply has not
    # landed in sessions.db yet must not be reaped, mirroring the watchdog's
    # own inconclusive-probe deferral.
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
    """Build a real-session activity probe for ``view``.

    This is the convenience wrapper that the watchdog callers use; it delegates
    to ``post_mortem.real_activity_for_worker`` with the fields ``view`` already
    carries (worktree_path, started_at, pid, log_path) so the rest of the
    codebase does not repeat that plumbing.
    """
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
