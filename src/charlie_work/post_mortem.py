from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .atomic_write import write_json_atomic
from .config import OrchestratorConfig, PostMortemConfig, SignatureRule, WatchdogConfig
from .failure_classifier import log_is_stream_json, signature_match_text

if TYPE_CHECKING:
    from .attempt_refs import AttemptSnapshot
    from .worker import WorkerView

_BLOCK_CONTENT_PREFIX = "Tool blocked:"

logger = logging.getLogger(__name__)

_TEMP_COPY_MAX_BYTES_DEFAULT = 256 * 1024 * 1024
_TEMP_COPY_RECLAIM_MAX_AGE_HOURS_DEFAULT = 2

_POSTMORTEM_TEMP_PREFIX = "charlie-work-postmortem-"


def _default_db_path() -> Path:
    appdata = os.environ.get("APPDATA")
    if appdata:
        return Path(appdata) / "devin" / "cli" / "sessions.db"
    return Path.home() / ".local" / "share" / "devin" / "cli" / "sessions.db"


def _resolve_db_path(configured: str) -> Path:
    if configured:
        return Path(os.path.expandvars(os.path.expanduser(configured)))
    return _default_db_path()


def _devin_logs_dir(db_path: Path) -> Path:
    return db_path.parent / "logs"


@dataclass(frozen=True)
class ActivitySource:
    name: str
    timestamp: datetime | None
    staleness_seconds: float | None
    error: str | None
    threshold_minutes: int | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "timestamp": self.timestamp.isoformat() if self.timestamp is not None else None,
            "staleness_seconds": self.staleness_seconds,
            "error": self.error,
            "threshold_minutes": self.threshold_minutes,
        }


@dataclass(frozen=True)
class RealActivityProbe:
    sources: tuple[ActivitySource, ...]
    latest_timestamp: datetime | None = field(init=False)
    latest_source: str | None = field(init=False)

    def __post_init__(self) -> None:
        latest: datetime | None = None
        latest_source: str | None = None
        for source in self.sources:
            if source.timestamp is not None:
                if latest is None or source.timestamp > latest:
                    latest = source.timestamp
                    latest_source = source.name
        object.__setattr__(self, "latest_timestamp", latest)
        object.__setattr__(self, "latest_source", latest_source)

    def is_fresh(self, default_threshold_minutes: int) -> bool:
        for source in self.sources:
            if source.timestamp is None or source.staleness_seconds is None:
                continue
            threshold = source.threshold_minutes
            if threshold is None:
                threshold = default_threshold_minutes
            if source.staleness_seconds <= threshold * 60:
                return True
        return False

    def to_payload(self) -> dict[str, Any]:
        return {
            "sources": [source.to_payload() for source in self.sources],
            "latest_timestamp": self.latest_timestamp.isoformat()
            if self.latest_timestamp is not None
            else None,
            "latest_source": self.latest_source,
        }


@dataclass(frozen=True)
class MessageNode:
    role: str
    content: str
    created_at: str | None = None
    tool_name: str | None = None


@dataclass(frozen=True)
class AttemptAttachment:
    ref: str
    ahead_of_main: int | None
    recorded_at: str


@dataclass(frozen=True)
class PostMortemRecord:
    issue_number: int
    generated_at: str
    db_path: str
    matched: bool
    session_id: str | None = None
    extraction_error: str | None = None
    terminal_tool: str | None = None
    terminal_reason: str | None = None
    failure_kind: str | None = None
    message_nodes: tuple[MessageNode, ...] = ()
    window_start_fallback: str | None = None
    attempts: tuple[AttemptAttachment, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_dict(payload: dict[str, Any]) -> PostMortemRecord:
        nodes = payload.get("message_nodes") or []
        attempts = payload.get("attempts") or []
        return PostMortemRecord(
            issue_number=int(payload["issue_number"]),
            generated_at=str(payload.get("generated_at", "")),
            db_path=str(payload.get("db_path", "")),
            matched=bool(payload.get("matched", False)),
            session_id=payload.get("session_id"),
            extraction_error=payload.get("extraction_error"),
            terminal_tool=payload.get("terminal_tool"),
            terminal_reason=payload.get("terminal_reason"),
            failure_kind=payload.get("failure_kind"),
            message_nodes=tuple(
                MessageNode(
                    role=str(n.get("role", "")),
                    content=str(n.get("content", "")),
                    created_at=n.get("created_at"),
                    tool_name=n.get("tool_name"),
                )
                for n in nodes
                if isinstance(n, dict)
            ),
            window_start_fallback=payload.get("window_start_fallback"),
            attempts=tuple(
                AttemptAttachment(
                    ref=str(a.get("ref", "")),
                    ahead_of_main=a.get("ahead_of_main"),
                    recorded_at=str(a.get("recorded_at", "")),
                )
                for a in attempts
                if isinstance(a, dict)
            ),
        )


def _sidecar_path(sessions_dir: Path, issue_number: int) -> Path:
    return sessions_dir / f"issue-{issue_number}.post-mortem.json"


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    write_json_atomic(path, value)


def read_post_mortem(sessions_dir: Path, issue_number: int) -> PostMortemRecord | None:
    path = _sidecar_path(sessions_dir, issue_number)
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        return PostMortemRecord.from_dict(payload)
    except (KeyError, ValueError, TypeError):
        return None


def _reclaim_stale_temp_copies(max_age_hours: int) -> int:
    if max_age_hours <= 0:
        return 0
    temp_root = Path(tempfile.gettempdir())
    cutoff = datetime.now(UTC).timestamp() - max_age_hours * 3600
    reclaimed = 0
    try:
        candidates = list(temp_root.glob(f"{_POSTMORTEM_TEMP_PREFIX}*"))
    except OSError:
        return 0
    for entry in candidates:
        if not entry.is_dir():
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if mtime > cutoff:
            continue
        shutil.rmtree(entry, ignore_errors=True)
        if not entry.exists():
            reclaimed += 1
        else:
            logger.warning(
                "post_mortem: failed to reclaim stale temp dir %s (older than %dh); "
                "manual cleanup may be needed (issue #1234).",
                entry,
                max_age_hours,
            )
    if reclaimed:
        logger.info(
            "post_mortem: reclaimed %d stale charlie-work-postmortem temp dir(s) older than %dh.",
            reclaimed,
            max_age_hours,
        )
    return reclaimed


def _open_readonly(
    db_path: Path,
    *,
    temp_copy_max_bytes: int = _TEMP_COPY_MAX_BYTES_DEFAULT,
    reclaim_max_age_hours: int = _TEMP_COPY_RECLAIM_MAX_AGE_HOURS_DEFAULT,
) -> tuple[sqlite3.Connection | None, Path | None, str | None]:
    if not db_path.exists():
        return None, None, f"sessions.db not found at {db_path}"

    uri = f"file:{db_path.as_posix()}?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        conn.execute("SELECT 1").fetchone()
        return conn, None, None
    except sqlite3.Error:
        pass

    _reclaim_stale_temp_copies(reclaim_max_age_hours)
    try:
        db_size = db_path.stat().st_size
    except OSError as exc:
        return None, None, f"failed to stat sessions.db: {exc}"
    if db_size > temp_copy_max_bytes:
        return (
            None,
            None,
            f"sessions.db is {db_size} bytes (> {temp_copy_max_bytes} limit); "
            "skipping temp-copy fallback to avoid a multi-GB temp write",
        )
    try:
        tmp_dir = Path(tempfile.mkdtemp(prefix=_POSTMORTEM_TEMP_PREFIX))
        tmp_copy = tmp_dir / "sessions.db"
        shutil.copy2(db_path, tmp_copy)
        conn = sqlite3.connect(f"file:{tmp_copy.as_posix()}?mode=ro", uri=True, timeout=5)
        conn.execute("SELECT 1").fetchone()
        return conn, tmp_copy, None
    except (OSError, sqlite3.Error) as exc:
        return None, None, f"failed to open sessions.db (locked or corrupt): {exc}"


def _cleanup_temp_copy(temp_copy_path: Path | None) -> None:
    if temp_copy_path is None:
        return
    temp_dir = temp_copy_path.parent
    shutil.rmtree(temp_dir, ignore_errors=True)
    if temp_dir.exists():
        logger.warning(
            "post_mortem: failed to clean up temp copy dir %s; it may need "
            "manual removal (issue #1234).",
            temp_dir,
        )


def _parse_session_created_at(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(value, tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return datetime.fromtimestamp(float(text), tz=UTC)
        except (OverflowError, ValueError):
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed
    return None


def _normalize_working_directory(path: str) -> tuple[str, ...]:
    if not isinstance(path, str):
        path = str(path)
    lowered = path.lower().replace("\\", "/")
    parts = [part for part in lowered.split("/") if part]
    if parts and len(parts[0]) == 2 and parts[0][1] == ":" and parts[0][0].isalpha():
        parts[0] = parts[0][0]
    return tuple(parts)


_WORKING_DIRECTORY_SUFFIX_SEGMENTS = 2


def _working_directory_suffix(path: str) -> tuple[str, ...]:
    normalized = _normalize_working_directory(path)
    if len(normalized) < _WORKING_DIRECTORY_SUFFIX_SEGMENTS:
        return normalized
    return normalized[-_WORKING_DIRECTORY_SUFFIX_SEGMENTS:]


def _find_matching_session(
    conn: sqlite3.Connection,
    working_directory: str,
    window_start: datetime,
    window_end: datetime,
) -> tuple[str | None, str | None]:
    try:
        cursor = conn.execute(
            "SELECT id, created_at FROM sessions WHERE working_directory = ?",
            (working_directory,),
        )
        exact_rows = cursor.fetchall()
    except sqlite3.Error as exc:
        return None, f"sessions table query failed (schema drift?): {exc}"

    if exact_rows:
        rows = exact_rows
    else:
        try:
            cursor = conn.execute("SELECT id, working_directory, created_at FROM sessions")
            all_rows = cursor.fetchall()
        except sqlite3.Error as exc:
            return None, f"sessions table query failed (schema drift?): {exc}"

        target_norm = _normalize_working_directory(working_directory)
        norm_rows = [
            (row[0], row[2])
            for row in all_rows
            if _normalize_working_directory(row[1]) == target_norm
        ]
        if norm_rows:
            rows = norm_rows
        else:
            target_suffix = _working_directory_suffix(working_directory)
            suffix_rows = [
                (row[0], row[2])
                for row in all_rows
                if target_suffix and _working_directory_suffix(row[1]) == target_suffix
            ]
            if suffix_rows:
                rows = suffix_rows
            else:
                rows = []

        if not rows:
            distinct = sorted({str(row[1]) for row in all_rows if row[1] is not None})[:10]
            if distinct:
                return (
                    None,
                    f"no session found matching working_directory; sample distinct working_directory values in sessions.db: {distinct}",
                )
            return None, "no session found matching working_directory"

    candidates: list[tuple[datetime, str]] = []
    for row in rows:
        parsed = _parse_session_created_at(row[1])
        if parsed is None:
            continue
        if window_start <= parsed <= window_end:
            candidates.append((parsed, str(row[0])))

    if not candidates:
        return None, "no session found matching working_directory within the time window"

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1], None


def _parse_chat_message(raw: Any) -> tuple[str, str, dict[str, str], str | None]:
    text = raw if isinstance(raw, str) else str(raw)
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return "", text, {}, None
    if not isinstance(payload, dict):
        return "", text, {}, None
    role = payload.get("role")
    content = payload.get("content")
    if not isinstance(content, str):
        content = json.dumps(content) if content is not None else ""
    tool_call_names: dict[str, str] = {}
    tool_calls = payload.get("tool_calls")
    if isinstance(tool_calls, list):
        for call in tool_calls:
            if isinstance(call, dict):
                call_id = call.get("id")
                call_name = call.get("name")
                if isinstance(call_id, str) and isinstance(call_name, str):
                    tool_call_names[call_id] = call_name
    tool_call_id = payload.get("tool_call_id")
    return (
        role if isinstance(role, str) else "",
        content,
        tool_call_names,
        tool_call_id if isinstance(tool_call_id, str) else None,
    )


def _extract_last_n_nodes(
    conn: sqlite3.Connection, session_id: str, limit: int
) -> tuple[tuple[MessageNode, ...], str | None]:
    try:
        cursor = conn.execute(
            "SELECT chat_message, created_at FROM message_nodes "
            "WHERE session_id = ? ORDER BY node_id DESC LIMIT ?",
            (session_id, limit),
        )
        rows = cursor.fetchall()
    except sqlite3.Error as exc:
        return (), f"message_nodes table query failed (schema drift?): {exc}"

    nodes: list[MessageNode] = []
    tool_call_names: dict[str, str] = {}
    for chat_message, created_raw in reversed(rows):
        role, content, call_names, tool_call_id = _parse_chat_message(chat_message)
        tool_call_names.update(call_names)
        created_dt = _parse_session_created_at(created_raw)
        if created_dt is not None:
            created_at = created_dt.isoformat()
        else:
            created_at = str(created_raw) if created_raw is not None else None
        nodes.append(
            MessageNode(
                role=role,
                content=content,
                created_at=created_at,
                tool_name=tool_call_names.get(tool_call_id) if tool_call_id else None,
            )
        )
    return tuple(nodes), None


def _terminal_tool_name(content: str) -> str | None:
    try:
        payload = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return None
    if isinstance(payload, dict):
        tool = payload.get("tool") or payload.get("tool_name") or payload.get("name")
        if isinstance(tool, str):
            return tool
    return None


def _classify_nodes(
    nodes: tuple[MessageNode, ...], signature_rules: tuple[SignatureRule, ...]
) -> tuple[str | None, str | None, str | None]:
    tool_nodes = [n for n in nodes if n.role == "tool"]
    if not tool_nodes:
        return None, None, None

    terminal_node = tool_nodes[-1]
    terminal_tool = terminal_node.tool_name or _terminal_tool_name(terminal_node.content)

    for node in reversed(tool_nodes):
        for rule in signature_rules:
            try:
                if re.search(rule.pattern, node.content, re.IGNORECASE):
                    reason = node.content
                    if node.content.startswith(_BLOCK_CONTENT_PREFIX):
                        reason = node.content[len(_BLOCK_CONTENT_PREFIX) :].strip()
                    return (
                        rule.kind,
                        reason,
                        terminal_tool or node.tool_name or _terminal_tool_name(node.content),
                    )
            except re.error:
                continue

    return None, None, terminal_tool


def _events_path_from_log(log_path: Path) -> Path:
    name = log_path.name
    if name.endswith(".claude.log"):
        return log_path.with_name(name[: -len(".claude.log")] + ".events.jsonl")
    return log_path.with_suffix(".events.jsonl")


def _last_event_timestamp(events_path: Path) -> datetime | None:
    if not events_path.exists():
        return None

    latest: datetime | None = None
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
                timestamp_str = event.get("timestamp")
                if not isinstance(timestamp_str, str):
                    continue
                try:
                    timestamp = datetime.fromisoformat(timestamp_str)
                    if timestamp.tzinfo is None:
                        timestamp = timestamp.replace(tzinfo=UTC)
                    if latest is None or timestamp > latest:
                        latest = timestamp
                except (ValueError, TypeError):
                    continue
    except OSError:
        return None
    return latest


_WORKTREE_MTIME_CHECKOUT_BUFFER_SECONDS = 1


def _worktree_mtime_source(
    worktree_path: str,
    watchdog_config: WatchdogConfig | None,
    now: datetime,
    start_baseline: datetime | None = None,
) -> ActivitySource | None:
    name = "worktree_files_mtime"
    if watchdog_config is None or not watchdog_config.worktree_mtime_enabled:
        return None

    if not worktree_path:
        return ActivitySource(
            name=name,
            timestamp=None,
            staleness_seconds=None,
            error="no worktree_path provided",
        )

    path = Path(worktree_path)
    try:
        if not path.is_dir():
            return ActivitySource(
                name=name,
                timestamp=None,
                staleness_seconds=None,
                error=f"worktree path is not a directory: {worktree_path}",
            )
    except OSError as exc:
        return ActivitySource(
            name=name,
            timestamp=None,
            staleness_seconds=None,
            error=f"worktree path stat failed: {exc}",
        )

    exclude = set(watchdog_config.worktree_mtime_exclude_dirs)
    max_depth = watchdog_config.worktree_mtime_max_depth
    base_parts = len(path.parts)
    max_mtime: float | None = None

    if start_baseline is not None and start_baseline.tzinfo is None:
        start_baseline = start_baseline.replace(tzinfo=UTC)

    try:
        for root, dirs, files in os.walk(path, topdown=True):
            root_path = Path(root)
            current_depth = len(root_path.parts) - base_parts
            if current_depth >= max_depth:
                dirs[:] = []
            else:
                dirs[:] = [d for d in dirs if d not in exclude]
            for filename in files:
                file_path = root_path / filename
                try:
                    st = os.lstat(file_path)
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    if start_baseline is not None:
                        cutoff = start_baseline + timedelta(
                            seconds=_WORKTREE_MTIME_CHECKOUT_BUFFER_SECONDS
                        )
                        if st.st_mtime <= cutoff.timestamp():
                            continue
                    if max_mtime is None or st.st_mtime > max_mtime:
                        max_mtime = st.st_mtime
                except OSError:
                    continue
    except OSError as exc:
        return ActivitySource(
            name=name,
            timestamp=None,
            staleness_seconds=None,
            error=f"worktree walk failed: {exc}",
        )

    if max_mtime is not None:
        timestamp = datetime.fromtimestamp(max_mtime, tz=UTC)
        return ActivitySource(
            name=name,
            timestamp=timestamp,
            staleness_seconds=(now - timestamp).total_seconds(),
            error=None,
            threshold_minutes=watchdog_config.worktree_mtime_threshold_minutes,
        )

    if start_baseline is not None:
        return ActivitySource(
            name=name,
            timestamp=start_baseline,
            staleness_seconds=(now - start_baseline).total_seconds(),
            error=None,
            threshold_minutes=0,
        )

    return ActivitySource(
        name=name,
        timestamp=None,
        staleness_seconds=None,
        error="no eligible worktree files found",
    )


_DEVIN_ADAPTER_KINDS = frozenset({"devin", "devin-shell"})


def real_activity_for_worker(
    pm_config: PostMortemConfig,
    worktree_path: str,
    started_at: str,
    pid: int | None,
    now: datetime,
    log_path: str | None = None,
    watchdog_config: WatchdogConfig | None = None,
    worker_kind: str | None = None,
) -> RealActivityProbe:
    sources: list[ActivitySource] = []
    db_path = _resolve_db_path(pm_config.db_path)
    logs_dir = _devin_logs_dir(db_path)

    consult_devin_sources = worker_kind is None or worker_kind in _DEVIN_ADAPTER_KINDS

    start_baseline: datetime | None = None
    try:
        start_baseline = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        if start_baseline.tzinfo is None:
            start_baseline = start_baseline.replace(tzinfo=UTC)
    except (ValueError, TypeError):
        pass

    if consult_devin_sources:
        conn: sqlite3.Connection | None = None
        temp_copy_path: Path | None = None
        db_error: str | None = None
        db_timestamp: datetime | None = None
        try:
            conn, temp_copy_path, db_error = _open_readonly(
                db_path,
                temp_copy_max_bytes=pm_config.temp_copy_max_bytes,
                reclaim_max_age_hours=pm_config.temp_copy_reclaim_max_age_hours,
            )
            if conn is None:
                sources.append(
                    ActivitySource(
                        name="sessions.db", timestamp=None, staleness_seconds=None, error=db_error
                    )
                )
            else:
                margin = timedelta(seconds=pm_config.match_window_margin_seconds)
                if start_baseline is not None:
                    window_start = start_baseline - margin
                else:
                    lookback = timedelta(seconds=pm_config.unparseable_started_at_lookback_seconds)
                    window_start = now - lookback
                window_end = now + margin

                session_id, match_error = _find_matching_session(
                    conn, worktree_path, window_start, window_end
                )
                if session_id is None:
                    sources.append(
                        ActivitySource(
                            name="sessions.db",
                            timestamp=None,
                            staleness_seconds=None,
                            error=match_error,
                        )
                    )
                else:
                    try:
                        row = conn.execute(
                            "SELECT created_at FROM message_nodes "
                            "WHERE session_id = ? ORDER BY node_id DESC LIMIT 1",
                            (session_id,),
                        ).fetchone()
                        if row is None:
                            db_error = "no message_nodes for matched session"
                        else:
                            db_timestamp = _parse_session_created_at(row[0])
                            if db_timestamp is None:
                                db_error = f"unparseable message_nodes.created_at {row[0]!r}"
                    except sqlite3.Error as exc:
                        db_error = f"message_nodes query failed (schema drift?): {exc}"

                    if db_timestamp is None:
                        sources.append(
                            ActivitySource(
                                name="sessions.db",
                                timestamp=None,
                                staleness_seconds=None,
                                error=db_error,
                            )
                        )
                    else:
                        sources.append(
                            ActivitySource(
                                name="sessions.db",
                                timestamp=db_timestamp,
                                staleness_seconds=(now - db_timestamp).total_seconds(),
                                error=None,
                            )
                        )
        except Exception as exc:
            sources.append(
                ActivitySource(
                    name="sessions.db",
                    timestamp=None,
                    staleness_seconds=None,
                    error=f"unexpected: {exc}",
                )
            )
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            _cleanup_temp_copy(temp_copy_path)

    if consult_devin_sources:
        per_pid_timestamp: datetime | None = None
        per_pid_error: str | None = None
        if pid is None:
            per_pid_error = "no pid"
        elif not logs_dir.is_dir():
            per_pid_error = "per-PID log directory not found"
        else:
            try:
                log_paths = list(logs_dir.glob(f"devin_*_{pid}.log"))
                if not log_paths:
                    per_pid_error = "no per-PID log found"
                else:
                    latest_log = max(log_paths, key=lambda p: p.stat().st_mtime)
                    per_pid_timestamp = datetime.fromtimestamp(latest_log.stat().st_mtime, tz=UTC)
            except OSError as exc:
                per_pid_error = f"per-PID log stat failed: {exc}"

        if per_pid_timestamp is None:
            sources.append(
                ActivitySource(
                    name="devin_per_pid_log",
                    timestamp=None,
                    staleness_seconds=None,
                    error=per_pid_error,
                )
            )
        else:
            sources.append(
                ActivitySource(
                    name="devin_per_pid_log",
                    timestamp=per_pid_timestamp,
                    staleness_seconds=(now - per_pid_timestamp).total_seconds(),
                    error=None,
                )
            )

    if log_path:
        events_path = _events_path_from_log(Path(log_path))
        if events_path.exists():
            try:
                events_stat = events_path.stat()
                events_mtime = datetime.fromtimestamp(events_stat.st_mtime, tz=UTC)
                last_event_ts = _last_event_timestamp(events_path)
                timestamp = events_mtime
                if last_event_ts is not None and last_event_ts > timestamp:
                    timestamp = last_event_ts
                sources.append(
                    ActivitySource(
                        name="claude_events_jsonl",
                        timestamp=timestamp,
                        staleness_seconds=(now - timestamp).total_seconds(),
                        error=None,
                    )
                )
            except OSError as exc:
                sources.append(
                    ActivitySource(
                        name="claude_events_jsonl",
                        timestamp=None,
                        staleness_seconds=None,
                        error=f"events.jsonl read failed: {exc}",
                    )
                )

    worktree_source = _worktree_mtime_source(worktree_path, watchdog_config, now, start_baseline)
    if worktree_source is not None:
        sources.append(worktree_source)

    return RealActivityProbe(sources=tuple(sources))


def _write_failure_kind_to_sidecar(
    sessions_dir: Path, worker: WorkerView, failure_kind: str
) -> None:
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
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(payload, dict):
        return
    if payload.get("failure_kind") is not None:
        return
    payload["failure_kind"] = failure_kind
    profile.sidecar.write(sidecar_path, payload)


def _classify_via_sessions_db(
    sessions_dir: Path,
    pm_config: PostMortemConfig,
    worker: WorkerView,
    resolved_now: datetime,
) -> str | None:
    db_path = _resolve_db_path(pm_config.db_path)

    conn, temp_copy_path, open_error = _open_readonly(
        db_path,
        temp_copy_max_bytes=pm_config.temp_copy_max_bytes,
        reclaim_max_age_hours=pm_config.temp_copy_reclaim_max_age_hours,
    )
    if conn is None:
        _try_write_record(
            sessions_dir,
            PostMortemRecord(
                issue_number=worker.issue_number,
                generated_at=resolved_now.isoformat(),
                db_path=str(db_path),
                matched=False,
                extraction_error=open_error,
            ),
        )
        return None

    try:
        margin = timedelta(seconds=pm_config.match_window_margin_seconds)
        window_start_fallback: str | None = None
        try:
            started_at = datetime.fromisoformat(worker.started_at)
            if started_at.tzinfo is None:
                started_at = started_at.replace(tzinfo=UTC)
            window_start = started_at - margin
        except (ValueError, TypeError):
            window_start_fallback = "unparseable_started_at"
            lookback = timedelta(seconds=pm_config.unparseable_started_at_lookback_seconds)
            window_start = resolved_now - lookback
        window_end = resolved_now + margin

        session_id, match_error = _find_matching_session(
            conn, worker.worktree_path, window_start, window_end
        )
        if session_id is None:
            _try_write_record(
                sessions_dir,
                PostMortemRecord(
                    issue_number=worker.issue_number,
                    generated_at=resolved_now.isoformat(),
                    db_path=str(db_path),
                    matched=False,
                    extraction_error=match_error,
                    window_start_fallback=window_start_fallback,
                ),
            )
            return None

        nodes, extract_error = _extract_last_n_nodes(
            conn, session_id, pm_config.message_node_limit
        )
        failure_kind, reason, terminal_tool = _classify_nodes(nodes, pm_config.signature_rules)

        record = PostMortemRecord(
            issue_number=worker.issue_number,
            generated_at=resolved_now.isoformat(),
            db_path=str(db_path),
            matched=True,
            session_id=session_id,
            extraction_error=extract_error,
            terminal_tool=terminal_tool,
            terminal_reason=reason,
            failure_kind=failure_kind,
            message_nodes=nodes,
            window_start_fallback=window_start_fallback,
        )
        _try_write_record(sessions_dir, record)

        return failure_kind if failure_kind == "worker_blocked" else None
    finally:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        _cleanup_temp_copy(temp_copy_path)


def _classify_worker_blocked_from_log_tail(
    log_path: Path, signature_rules: tuple[SignatureRule, ...]
) -> bool:
    if not log_path.exists():
        return False
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    tail = log_text[-2048:] if len(log_text) > 2048 else log_text
    match_text = signature_match_text(
        tail,
        cut=len(log_text) > len(tail),
        stream_json=log_is_stream_json(log_text),
    )
    for rule in signature_rules:
        if rule.kind != "worker_blocked":
            continue
        try:
            if re.search(rule.pattern, match_text, re.IGNORECASE):
                return True
        except re.error:
            continue
    return False


def classify_and_record(
    sessions_dir: Path,
    config: OrchestratorConfig,
    worker: WorkerView,
    *,
    now: datetime | None = None,
) -> str | None:
    pm_config = config.post_mortem
    resolved_now = now or datetime.now(UTC)

    if pm_config.enabled:
        if _classify_via_sessions_db(sessions_dir, pm_config, worker, resolved_now) == (
            "worker_blocked"
        ):
            _write_failure_kind_to_sidecar(sessions_dir, worker, "worker_blocked")
            return "worker_blocked"

        if _classify_worker_blocked_from_log_tail(
            Path(worker.log_path), pm_config.signature_rules
        ):
            _write_failure_kind_to_sidecar(sessions_dir, worker, "worker_blocked")
            return "worker_blocked"

    return None


def _try_write_record(sessions_dir: Path, record: PostMortemRecord) -> None:
    try:
        _write_json_atomic(_sidecar_path(sessions_dir, record.issue_number), record.to_dict())
    except OSError:
        pass


def merge_attempt_snapshot(
    sessions_dir: Path,
    issue_number: int,
    attempt_snapshot: AttemptSnapshot,
    *,
    now: datetime | None = None,
) -> None:
    if attempt_snapshot.ref_name is None:
        return
    existing = read_post_mortem(sessions_dir, issue_number)
    if existing is None:
        return
    attachment = AttemptAttachment(
        ref=attempt_snapshot.ref_name,
        ahead_of_main=attempt_snapshot.ahead_of_main_count,
        recorded_at=(now or datetime.now(UTC)).isoformat(),
    )
    updated = dataclasses.replace(existing, attempts=(*existing.attempts, attachment))
    _try_write_record(sessions_dir, updated)


__all__ = [
    "ActivitySource",
    "AttemptAttachment",
    "MessageNode",
    "PostMortemRecord",
    "RealActivityProbe",
    "classify_and_record",
    "merge_attempt_snapshot",
    "read_post_mortem",
    "real_activity_for_worker",
]
