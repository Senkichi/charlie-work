from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psutil
import yaml

_alarms_path = Path(__file__).resolve().parent / "heartbeat_event_alarms.py"
_alarms_spec: Any = importlib.util.spec_from_file_location("_heartbeat_event_alarms", _alarms_path)
_event_alarms = importlib.util.module_from_spec(_alarms_spec)
sys.modules[_alarms_spec.name] = _event_alarms
_alarms_spec.loader.exec_module(_event_alarms)

EXPECTED_OPERATIONAL_KINDS = _event_alarms.EXPECTED_OPERATIONAL_KINDS
check_error_events = _event_alarms.check_error_events
check_warning_events = _event_alarms.check_warning_events
check_infra_blocked_events = _event_alarms.check_infra_blocked_events
check_draft_pr_blocked_events = _event_alarms.check_draft_pr_blocked_events
check_ci_headroom_unavailable = _event_alarms.check_ci_headroom_unavailable
check_local_lane_kill_switch_stalled = _event_alarms.check_local_lane_kill_switch_stalled
check_mergequeue_stalled = _event_alarms.check_mergequeue_stalled

_worktree_path = Path(__file__).resolve().parent / "heartbeat_worktree.py"
_worktree_spec: Any = importlib.util.spec_from_file_location("_heartbeat_worktree", _worktree_path)
_worktree_helpers = importlib.util.module_from_spec(_worktree_spec)
sys.modules[_worktree_spec.name] = _worktree_helpers
_worktree_spec.loader.exec_module(_worktree_helpers)

load_orchestrator_config = _worktree_helpers.load_orchestrator_config
_slugify_branch = _worktree_helpers._slugify_branch
_resolved_worktrees_dir = _worktree_helpers._resolved_worktrees_dir
_worktree_path_for_branch = _worktree_helpers._worktree_path_for_branch

_lr_path = Path(__file__).resolve().parent / "heartbeat_local_repo.py"
_lr_spec: Any = importlib.util.spec_from_file_location("_heartbeat_local_repo", _lr_path)
_local_repo = importlib.util.module_from_spec(_lr_spec)
sys.modules[_lr_spec.name] = _local_repo
_lr_spec.loader.exec_module(_local_repo)
FLEET_GLOBAL_CONFIG_FILENAME = _local_repo.FLEET_GLOBAL_CONFIG_FILENAME
LOCAL_ONLY_SKIP_DETAIL = _local_repo.LOCAL_ONLY_SKIP_DETAIL
_local_issues_enabled = _local_repo.local_issues_enabled

_gate_path = Path(__file__).resolve().parent / "heartbeat_armable_gate.py"
_gate_spec: Any = importlib.util.spec_from_file_location("_heartbeat_armable_gate", _gate_path)
_armable_gate = importlib.util.module_from_spec(_gate_spec)
sys.modules[_gate_spec.name] = _armable_gate
_gate_spec.loader.exec_module(_armable_gate)
_armable_gate.bind(sys.modules[__name__])

ARMABLE_RUNWAY_FLOOR_DEFAULT = _armable_gate.ARMABLE_RUNWAY_FLOOR_DEFAULT
ARMED_LABEL = _armable_gate.ARMED_LABEL
ARMABLE_GATING_LABELS = _armable_gate.ARMABLE_GATING_LABELS
ARMABLE_PREVIEW_LIMIT = _armable_gate.ARMABLE_PREVIEW_LIMIT
check_armable_backlog = _armable_gate.check_armable_backlog

_sm_path = Path(__file__).resolve().parent / "heartbeat_stale_mentions.py"
_sm_spec: Any = importlib.util.spec_from_file_location("_heartbeat_stale_mentions", _sm_path)
_stale_mentions = importlib.util.module_from_spec(_sm_spec)
sys.modules[_sm_spec.name] = _stale_mentions
_sm_spec.loader.exec_module(_stale_mentions)

_MarkdownStructure = _stale_mentions._MarkdownStructure
_md_split_lines = _stale_mentions._md_split_lines
_md_strip_marker_indent = _stale_mentions._md_strip_marker_indent
_md_find_fence_close = _stale_mentions._md_find_fence_close
_scan_markdown_structure = _stale_mentions._scan_markdown_structure
_strip_fenced_code_blocks = _stale_mentions._strip_fenced_code_blocks
_has_preceding_negation = _stale_mentions._has_preceding_negation
_is_quoted = _stale_mentions._is_quoted
_mentioned_issue_numbers = _stale_mentions._mentioned_issue_numbers
_branch_issue_number = _stale_mentions._branch_issue_number
_is_non_closing_context = _stale_mentions._is_non_closing_context
issue_mention_occurrences = _stale_mentions.issue_mention_occurrences
STALE_MENTION_PARKED_LABELS_DEFAULT = _stale_mentions.STALE_MENTION_PARKED_LABELS_DEFAULT
parked_label_names = _stale_mentions.parked_label_names
BOT_AUTHOR_LOGINS = _stale_mentions.BOT_AUTHOR_LOGINS
pr_author_is_bot = _stale_mentions.pr_author_is_bot
lifecycle_label_names = _stale_mentions.lifecycle_label_names
mention_exempt_by_label = _stale_mentions.mention_exempt_by_label
get_merged_commit_messages = _stale_mentions.get_merged_commit_messages

_ha, _haf = _event_alarms.load_alarm_leaves()
_haff = _event_alarms.load_foreman_alarm_leaf()
_ALARMS_UNAVAILABLE = (
    "cannot evaluate: heartbeat_alarms leaves not importable and not loadable from src/"
)

GH_TIMEOUT_SECONDS = 30
ISSUE_LIST_LIMIT = 200
MERGED_PR_LOOKBACK_LIMIT = 5

QUEUED_STALE_MINUTES = 20

REVIEW_CLAIM_STALE_MINUTES = 45
LOG_FRESHNESS_STALE_MINUTES = _haf.LOG_FRESHNESS_STALE_MINUTES if _haf else 30
LOOP_PASS_STALE_MINUTES = _haf.LOOP_PASS_STALE_MINUTES if _haf else 90
MERGEQUEUE_STALL_BEATS = 2
GRAPHQL_RATE_LIMIT_MIN_REMAINING = 500
DISPATCH_THROTTLE_MAX_MINUTES = 30
MIN_BEAT_INTERVAL_MINUTES = 10
CHARLIE_STATUS_TIMEOUT_SECONDS = 120
STATUS_CACHE_STALE_SECONDS = 1800

IN_PROGRESS_STALE_WORKTREE_MINUTES = 30

_WORKTREE_MTIME_SCAN_FILE_CAP = 5000

SUPERVISOR_HEARTBEAT_FILENAME = "supervisor-heartbeat.json"
SUPERVISOR_HEARTBEAT_STALE_MULTIPLIER = _haf.SUPERVISOR_HEARTBEAT_STALE_MULTIPLIER if _haf else 2
SUPERVISOR_HEARTBEAT_DEFAULT_PASS_TIMEOUT_SECONDS = (
    _haf.SUPERVISOR_HEARTBEAT_DEFAULT_PASS_TIMEOUT_SECONDS if _haf else 1800
)

SUPERVISOR_WEDGE_LOOP_EVENT_KIND = "supervisor_wedge_loop"
SUPERVISOR_WEDGE_LOOP_LOOKBACK_HOURS = _haf.SUPERVISOR_WEDGE_LOOP_LOOKBACK_HOURS if _haf else 24

FOREMEN_DIRNAME = "foremen"
FOREMAN_NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
FOREMAN_STATE_FILENAME = "state.json"
FOREMAN_CHARTER_FILENAME = "charter.yaml"
FOREMAN_PASS_COMPLETED_KIND = "foreman_pass_completed"
FOREMAN_TURN_COMPLETED_KIND = "foreman_turn_completed"
FLEET_PAUSE_FILENAME = "fleet-pause.json"
FOREMAN_PASS_INTERVAL_DEFAULT_MINUTES = 5

try:
    from charlie_work import notify_digest_check as _ndc
    from charlie_work import notify_digest_heartbeat as _ndh
except ImportError:
    _ndc = None
    _ndh = None

NOTIFY_DIGEST_STALE_HOURS = _ndc.NOTIFY_DIGEST_STALE_HOURS if _ndc else 72
NOTIFY_RESOLUTION_EVENT_KIND = "notify_resolution"
NOTIFY_DIGEST_STALE_EVENT_KIND = "notify_digest_stale"

DISK_FREE_WARN_BYTES = 100 * 1024**3
DISK_FREE_WARN_RATIO = 0.05
DISK_FREE_ANOMALY_BYTES = 20 * 1024**3
DISK_FREE_ANOMALY_RATIO = 0.01

STALE_MENTION_PR_LOOKBACK_LIMIT = 300
STALE_MENTION_COMMIT_LOOKBACK = 500
STALE_MENTION_REPORT_CAP = 20

DELTA_SKIP_SUFFIX = " (delta skipped: last beat <10m ago)"

FLEET_TASK_NAME = "charlie-fleet-pass"
SCHTASKS_OK_RESULT_CODES = {0, 267009, 267011, -2147020576}

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@dataclass(frozen=True)
class RepoInfo:
    slug: str
    repo_root: Path
    state_dir: Path
    config_path: Path
    local_issues_enabled: bool = False
    retired: bool = False


@dataclass(frozen=True)
class SuppressionEntry:
    check: str
    issue: int
    expires: str
    repo: str | None = None
    match: str = ""
    note: str = ""

    def is_expired(self, now: datetime) -> bool:
        try:
            expires_date = datetime.strptime(self.expires, "%Y-%m-%d").date()
        except ValueError:
            return True
        return now.date() >= expires_date


SUPPRESSION_REGISTRY_FILENAME = "heartbeat-suppressions.yaml"


def suppression_registry_path() -> Path:
    override = os.environ.get("CHARLIE_WORK_HEARTBEAT_SUPPRESSIONS")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / SUPPRESSION_REGISTRY_FILENAME


def _is_iso_date(value: str) -> bool:
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


def load_suppression_registry(path: Path) -> tuple[list[SuppressionEntry], str | None]:
    if not path.exists():
        return [], None
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [], f"{path}: unreadable: {exc}"
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        return [], f"{path}: YAML parse error: {exc}"
    if data is None:
        return [], None
    if not isinstance(data, list):
        return [], f"{path}: expected a YAML list at the top level, got {type(data).__name__}"

    entries: list[SuppressionEntry] = []
    for idx, raw_entry in enumerate(data):
        if not isinstance(raw_entry, dict):
            return [], f"{path}: entry {idx} is not a mapping"
        check = raw_entry.get("check")
        if not isinstance(check, str) or not check:
            return [], f"{path}: entry {idx} missing required string field 'check'"
        issue = raw_entry.get("issue")
        if not isinstance(issue, int) or isinstance(issue, bool):
            return [], f"{path}: entry {idx} missing required integer field 'issue'"
        expires = raw_entry.get("expires")
        if not isinstance(expires, str) or not _is_iso_date(expires):
            return [], f"{path}: entry {idx} missing/invalid required ISO date field 'expires'"
        repo = raw_entry.get("repo")
        if repo is not None and not isinstance(repo, str):
            return [], f"{path}: entry {idx} field 'repo' must be a string"
        match = raw_entry.get("match", "")
        if not isinstance(match, str):
            return [], f"{path}: entry {idx} field 'match' must be a string"
        note = raw_entry.get("note", "")
        if not isinstance(note, str):
            return [], f"{path}: entry {idx} field 'note' must be a string"
        entries.append(
            SuppressionEntry(
                check=check, issue=issue, expires=expires, repo=repo, match=match, note=note
            )
        )
    return entries, None


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    anomaly: bool = False
    suppressions: list[SuppressionEntry] = field(default_factory=list)
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    _matched_indices: set[int] = field(default_factory=set, repr=False, compare=False)

    def ok(self, check: str, facts: str) -> None:
        self.lines.append(f"OK {check}: {facts}")

    def _find_suppression(self, check: str, detail: str) -> tuple[int, SuppressionEntry] | None:
        for idx, entry in enumerate(self.suppressions):
            if entry.repo is not None:
                if check != f"{entry.check} {entry.repo}":
                    continue
            else:
                if check != entry.check and not check.startswith(f"{entry.check} "):
                    continue
            if entry.match and entry.match not in detail:
                continue
            return idx, entry
        return None

    def anom(self, check: str, detail: str) -> None:
        found = self._find_suppression(check, detail)
        if found is not None:
            idx, entry = found
            self._matched_indices.add(idx)
            if entry.is_expired(self.now):
                self.lines.append(
                    f"ANOMALY {check}: [suppression #{entry.issue} EXPIRED {entry.expires}] {detail}"
                )
                self.anomaly = True
            else:
                self.lines.append(
                    f"SUPPRESSED {check}: [#{entry.issue} until {entry.expires}] {detail}"
                )
            return
        self.lines.append(f"ANOMALY {check}: {detail}")
        self.anomaly = True

    def warn(self, check: str, detail: str) -> None:
        self.lines.append(f"WARN {check}: {detail}")

    def suppression_summary(self) -> str | None:
        if not self.suppressions:
            return None
        active = sum(1 for e in self.suppressions if not e.is_expired(self.now))
        expired = len(self.suppressions) - active
        unmatched = sum(
            1 for idx in range(len(self.suppressions)) if idx not in self._matched_indices
        )
        return f"active={active} expired={expired} unmatched={unmatched}"


def fleet_dir() -> Path:
    override = os.environ.get("CHARLIE_WORK_FLEET_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return base / "charlie-work"


def state_file() -> Path:
    override = os.environ.get("CHARLIE_WORK_HEARTBEAT_STATE")
    if override:
        return Path(override)
    return fleet_dir() / "heartbeat-state.json"


def _repo_retired(
    entry: Mapping[str, Any],
    config_path: Path,
    repo_config: dict[str, Any],
    config_err: str | None,
) -> bool:
    recorded = bool(entry.get("retired", False))
    if config_err is not None or not config_path.exists():
        return recorded
    fleet = repo_config.get("fleet")
    if fleet is None:
        return False
    if not isinstance(fleet, dict):
        return recorded
    return bool(fleet.get("retired", False))


def load_repos() -> tuple[list[RepoInfo], str | None]:
    fleet_json = fleet_dir() / "fleet.json"
    if not fleet_json.exists():
        return [], f"fleet.json not found at {fleet_json}"
    try:
        data = json.loads(fleet_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], f"fleet.json unreadable: {exc}"
    repos_map = data.get("repos", {}) if isinstance(data, dict) else data
    if not isinstance(repos_map, dict):
        return [], f"fleet.json has no usable repos object (found {type(repos_map).__name__})"
    fleet_config, _fleet_err = load_orchestrator_config(fleet_dir() / FLEET_GLOBAL_CONFIG_FILENAME)
    repos: list[RepoInfo] = []
    for slug, entry in repos_map.items():
        if not isinstance(entry, dict):
            return [], (
                f"fleet.json entry {slug!r} is not an object (found {type(entry).__name__})"
            )
        root = entry.get("repo_root")
        if root is None or root == "":
            continue
        if not isinstance(root, str):
            return [], (
                f"fleet.json entry {slug!r} has a non-string repo_root ({type(root).__name__})"
            )
        if "state_dir" not in entry:
            continue
        state_dir = entry["state_dir"]
        if not isinstance(state_dir, str) or not state_dir:
            return [], f"fleet.json entry {slug!r} has no usable state_dir ({state_dir!r})"
        raw = entry.get("config_path")
        config_path = Path(str(raw) if raw else "orchestrator.config.yaml")
        if not config_path.is_absolute():
            config_path = Path(root) / config_path
        repo_config, config_err = load_orchestrator_config(config_path)
        repos.append(
            RepoInfo(
                slug=slug,
                repo_root=Path(root),
                state_dir=Path(state_dir),
                config_path=config_path,
                local_issues_enabled=_local_issues_enabled(repo_config, fleet_config),
                retired=_repo_retired(entry, config_path, repo_config, config_err),
            )
        )
    return repos, None


def run_gh_json(args: list[str], cwd: Path) -> tuple[bool, Any, str]:
    try:
        proc = subprocess.run(
            ["gh", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, None, f"gh {' '.join(args)} failed to run: {exc}"
    if proc.returncode != 0:
        stderr = proc.stderr.strip().replace("\n", " ")[:200]
        return False, None, f"gh {' '.join(args)} exited {proc.returncode}: {stderr}"
    try:
        return True, json.loads(proc.stdout), ""
    except json.JSONDecodeError as exc:
        return False, None, f"gh {' '.join(args)} produced invalid JSON: {exc}"


def get_blocked_issue_numbers(any_repo_root: Path) -> tuple[dict[str, set[int]], str]:
    try:
        proc = subprocess.run(
            ["charlie", "fleet", "status", "--json"],
            cwd=str(any_repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=CHARLIE_STATUS_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {}, f"charlie fleet status --json failed to run: {exc}"
    if proc.returncode != 0:
        stderr = proc.stderr.strip().replace("\n", " ")[:200]
        return {}, f"charlie fleet status --json exited {proc.returncode}: {stderr}"
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {}, f"charlie fleet status --json produced invalid JSON: {exc}"

    try:
        repos = payload["data"]["repos"]
        blocked_by_repo = {
            slug: {int(entry["issue"]) for entry in repo_data.get("blocked", [])}
            for slug, repo_data in repos.items()
        }
    except (KeyError, TypeError) as exc:
        return {}, f"charlie fleet status --json unexpected payload shape: {exc}"
    ages = {
        slug: a
        for slug, r in repos.items()
        if isinstance(a := r.get("cache_age_seconds"), (int, float))
    }
    stale = {slug: a for slug, a in ages.items() if a > STATUS_CACHE_STALE_SECONDS}
    if stale:
        slug, age = max(stale.items(), key=lambda item: item[1])
        return blocked_by_repo, (
            f"status snapshot cache {age:.0f}s old for {slug} "
            f"(>{STATUS_CACHE_STALE_SECONDS}s); blocked set may be stale"
        )
    return blocked_by_repo, ""


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def load_state() -> dict[str, Any]:
    path = state_file()
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(state: dict[str, Any]) -> None:
    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(path)


def _load_state_issues(repo: RepoInfo) -> dict[str, Any]:
    state_json = repo.state_dir / "state.json"
    if not state_json.exists():
        return {}
    try:
        data = json.loads(state_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    issues = data.get("issues")
    if not isinstance(issues, dict):
        return {}
    return issues


def _is_reparse_point(path: str) -> bool:
    if os.path.islink(path):
        return True
    if sys.platform == "win32":
        try:
            attrs = os.lstat(path).st_file_attributes
        except (OSError, AttributeError):
            return False
        return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    return False


def _newest_worktree_mtime(
    worktree: Path,
    *,
    threshold: datetime,
    file_cap: int = _WORKTREE_MTIME_SCAN_FILE_CAP,
) -> datetime | None:
    if not worktree.is_dir():
        return None
    newest: datetime | None = None
    scanned = 0
    for root, dirs, files in os.walk(worktree, followlinks=False):
        dirs[:] = [d for d in dirs if d != ".git" and not _is_reparse_point(os.path.join(root, d))]
        for fname in files:
            scanned += 1
            if scanned > file_cap:
                return newest
            fpath = os.path.join(root, fname)
            try:
                mtime = os.path.getmtime(fpath)
            except OSError:
                continue
            mt = datetime.fromtimestamp(mtime, tz=timezone.utc)
            if newest is None or mt > newest:
                newest = mt
                if mt >= threshold:
                    return newest
    return newest


def get_mergequeue_label(config_path: Path) -> str | None:
    config, _error = load_orchestrator_config(config_path)
    return config.get("auto_merge", {}).get("mergequeue_label")


def get_dispatch_cap(config_path: Path) -> int | None:
    config, _error = load_orchestrator_config(config_path)
    cap = config.get("dispatch", {}).get("max_concurrent_sessions")
    return cap if isinstance(cap, int) else None


def _last_dispatch_drain_signal(state_dir: Path) -> dict[str, Any] | None:
    db_path = state_dir / "events.db"
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error:
        return None
    try:
        try:
            table_row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone()
            if table_row is None:
                return None
            row = conn.execute(
                "SELECT payload FROM events WHERE kind = 'dispatch' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            return None
    finally:
        conn.close()
    if row is None:
        return None
    try:
        payload = json.loads(row[0])
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _governor_drain_note(
    persisting_count: int,
    governor: dict[str, Any],
    deferred_by_concurrency_count: int | None,
) -> str | None:
    cg = governor.get("concurrency_governor") if isinstance(governor, dict) else None
    if not isinstance(cg, dict):
        return None
    fleet_cap = cg.get("fleet_concurrency_limit")
    fleet_live = cg.get("fleet_live_session_count")
    dispatch_limit = cg.get("dispatch_limit")

    fleet_at_cap = (
        isinstance(fleet_cap, int) and isinstance(fleet_live, int) and fleet_live >= fleet_cap
    )
    deferred_at_cap = (
        isinstance(dispatch_limit, int)
        and isinstance(deferred_by_concurrency_count, int)
        and dispatch_limit <= deferred_by_concurrency_count
    )

    if not (fleet_at_cap or deferred_at_cap):
        return None

    parts = [f"backlog={persisting_count} draining at cap"]
    if fleet_at_cap:
        parts.append(f"fleet_live={fleet_live}/fleet_cap={fleet_cap}")
    if deferred_at_cap and isinstance(dispatch_limit, int):
        parts.append(f"dispatch_limit={dispatch_limit}")
    return " ".join(parts)


def check_orchestrator_config(report: Report, repo: RepoInfo) -> None:
    check = f"orchestrator-config {repo.slug}"
    if repo.config_path == Path(""):
        report.ok(check, "no config_path registered")
        return
    _config, error = load_orchestrator_config(repo.config_path)
    if error:
        report.anom(check, error)
    elif repo.config_path.exists():
        report.ok(check, f"{repo.config_path} readable")
    else:
        report.ok(check, f"{repo.config_path} not present (defaults apply)")


def check_dispatch_throttle(
    report: Report, repo: RepoInfo, *, now: datetime | None = None
) -> None:
    check = f"dispatch-throttle {repo.slug}"
    state_json = repo.state_dir / "state.json"
    if not state_json.exists():
        report.ok(check, "none (no state.json)")
        return
    try:
        data = json.loads(state_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        report.anom(check, f"state.json unreadable: {exc}")
        return

    throttled_until_raw = data.get("throttled_until") if isinstance(data, dict) else None
    until = parse_iso(throttled_until_raw)
    resolved_now = now if now is not None else datetime.now(timezone.utc)
    if until is None or until <= resolved_now:
        report.ok(check, "none")
        return

    remaining_min = round((until - resolved_now).total_seconds() / 60)
    facts = f"throttled until {throttled_until_raw} ({remaining_min} min remaining)"
    if remaining_min > DISPATCH_THROTTLE_MAX_MINUTES:
        report.anom(
            check, f"cooldown exceeds threshold={DISPATCH_THROTTLE_MAX_MINUTES}m ({facts})"
        )
    else:
        report.ok(check, facts)


def check_dispatch_coverage(
    report: Report,
    repo: RepoInfo,
    prev_repo_state: dict[str, Any],
    new_repo_state: dict[str, Any],
    skip_delta: bool,
    blocked_numbers: set[int] | None,
    blocked_err: str,
    *,
    now: datetime | None = None,
) -> None:
    check = f"dispatch-coverage {repo.slug}"
    if repo.local_issues_enabled:
        _local_repo.skip_dispatch_coverage(report, check, prev_repo_state, new_repo_state)
        check_dispatch_throttle(report, repo, now=now)
        check_in_progress_staleness(
            report, repo, [], prev_repo_state, new_repo_state, skip_delta, now=now
        )
        return
    args = [
        "issue",
        "list",
        "-R",
        repo.slug,
        "--label",
        "automated-ready",
        "--state",
        "open",
        "--json",
        "number,labels,updatedAt",
        "--limit",
        str(ISSUE_LIST_LIMIT),
    ]
    ok, data, err = run_gh_json(args, repo.repo_root)
    if not ok:
        report.anom(check, err)
        return

    dispatchable: list[int] = []
    queued: list[tuple[int, datetime | None]] = []
    in_progress: list[tuple[int, str | None]] = []
    for issue in data:
        names = {label["name"] for label in issue.get("labels", [])}
        agent_labels = {n for n in names if n.startswith("agent:")}
        number = issue["number"]
        is_blocked = blocked_numbers is not None and number in blocked_numbers
        if not agent_labels and not is_blocked:
            dispatchable.append(number)
        if "agent:queued" in agent_labels:
            queued.append((number, parse_iso(issue.get("updatedAt"))))
        if "agent:in-progress" in agent_labels:
            in_progress.append((number, issue.get("updatedAt")))

    reasons: list[str] = []
    cap = get_dispatch_cap(repo.config_path) if repo.config_path else None

    drain_note: str | None = None
    if skip_delta:
        new_repo_state["dispatchable_issues"] = prev_repo_state.get("dispatchable_issues", [])
    else:
        prev_dispatchable = set(prev_repo_state.get("dispatchable_issues", []))
        cur_dispatchable = set(dispatchable)
        persisting = sorted(prev_dispatchable & cur_dispatchable)
        if persisting:
            last_dispatch = _last_dispatch_drain_signal(repo.state_dir)
            if last_dispatch is not None:
                deferred_count = last_dispatch.get("deferred_by_concurrency_count")
                drain_note = _governor_drain_note(len(persisting), last_dispatch, deferred_count)
                if drain_note is None:
                    reasons.append(
                        f"issue(s) {persisting} dispatchable across 2 consecutive beats "
                        "(threshold: must clear within 1 beat)"
                    )
            elif cap is not None and len(in_progress) >= cap:
                drain_note = (
                    f"backlog={len(persisting)} draining at cap "
                    f"(in_progress={len(in_progress)}/cap={cap})"
                )
            else:
                reasons.append(
                    f"issue(s) {persisting} dispatchable across 2 consecutive beats "
                    "(threshold: must clear within 1 beat)"
                )
        new_repo_state["dispatchable_issues"] = sorted(cur_dispatchable)

    resolved_now = now if now is not None else datetime.now(timezone.utc)
    stale_queued = []
    for number, updated in queued:
        if updated is None:
            continue
        age_min = (resolved_now - updated).total_seconds() / 60
        if age_min > QUEUED_STALE_MINUTES:
            stale_queued.append((number, round(age_min)))
    if stale_queued:
        reasons.append(
            f"agent:queued stuck {stale_queued} minutes (threshold={QUEUED_STALE_MINUTES}m)"
        )

    facts = f"dispatchable={len(dispatchable)} queued={len(queued)} in_progress={len(in_progress)}"
    if cap is not None:
        facts += f" cap={cap}"
    if drain_note:
        facts = f"{drain_note}; {facts}"
    if skip_delta:
        facts += DELTA_SKIP_SUFFIX

    if reasons:
        if blocked_err:
            detail = (
                f"possibly-spurious due to blocked-issue lookup degraded: "
                f"{blocked_err}; {'; '.join(reasons)}"
            )
        else:
            detail = "; ".join(reasons)
        report.anom(check, f"{detail} ({facts})")
    else:
        if blocked_err:
            facts += f" (blocked-issue lookup degraded: {blocked_err}; result is sound)"
        report.ok(check, facts)

    check_dispatch_throttle(report, repo, now=resolved_now)
    check_in_progress_staleness(
        report, repo, in_progress, prev_repo_state, new_repo_state, skip_delta, now=now
    )


def check_in_progress_staleness(
    report: Report,
    repo: RepoInfo,
    in_progress: list[tuple[int, str | None]],
    prev_repo_state: dict[str, Any],
    new_repo_state: dict[str, Any],
    skip_delta: bool,
    *,
    now: datetime | None = None,
) -> None:
    check = f"in-progress-stale {repo.slug}"
    prev_map: dict[str, str] = prev_repo_state.get("in_progress", {})

    if repo.local_issues_enabled:
        _local_repo.skip_in_progress_staleness(report, check, prev_map, new_repo_state)
        return

    if skip_delta:
        new_repo_state["in_progress"] = prev_map
        report.ok(check, f"tracked={len(prev_map)} stale=0{DELTA_SKIP_SUFFIX}")
        return

    resolved_now = now if now is not None else datetime.now(timezone.utc)

    cur_map: dict[str, str] = {}
    stale: list[int] = []
    for number, updated_at in in_progress:
        if updated_at is None:
            continue
        cur_map[str(number)] = updated_at
        if prev_map.get(str(number)) == updated_at:
            stale.append(number)

    new_repo_state["in_progress"] = cur_map

    if not stale:
        report.ok(check, f"tracked={len(cur_map)} stale=0")
        return

    state_issues = _load_state_issues(repo)
    threshold = resolved_now - timedelta(minutes=IN_PROGRESS_STALE_WORKTREE_MINUTES)
    worktrees_root = _resolved_worktrees_dir(repo)
    truly_stale_details: list[str] = []
    worktree_fresh: list[str] = []

    for number in sorted(stale):
        entry = state_issues.get(str(number))
        branch = entry.get("branch_name") if isinstance(entry, dict) else None
        if not branch:
            truly_stale_details.append(f"#{number}: no events across 2 beats; no worktree found")
            continue
        worktree = _worktree_path_for_branch(repo, branch, worktrees_dir=worktrees_root)
        if not worktree.is_dir():
            truly_stale_details.append(f"#{number}: no events across 2 beats; no worktree found")
            continue
        newest = _newest_worktree_mtime(worktree, threshold=threshold)
        if newest is not None and newest >= threshold:
            age_min = (resolved_now - newest).total_seconds() / 60
            worktree_fresh.append(f"#{number} worktree mtime {round(age_min)}m")
        else:
            wt_age = (
                round((resolved_now - newest).total_seconds() / 60) if newest is not None else 0
            )
            truly_stale_details.append(
                f"#{number}: no events across 2 beats; worktree idle {wt_age}m"
            )

    if truly_stale_details:
        detail = "; ".join(truly_stale_details) + " (threshold: 2 beats)"
        report.anom(check, detail)
    else:
        facts = (
            f"tracked={len(cur_map)} events-stale={len(stale)} "
            f"worktree-fresh={len(worktree_fresh)}"
        )
        if worktree_fresh:
            facts += "; " + ", ".join(worktree_fresh)
        report.ok(check, facts)


def _read_review_decision_payload(decision_path: Path) -> dict[str, Any] | None:
    if not decision_path.exists():
        return None
    try:
        data = json.loads(decision_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _claim_is_open(decision_path: Path) -> bool:
    data = _read_review_decision_payload(decision_path)
    if data is None:
        return True
    return data.get("decision") == "pending"


def _reviewer_pid_alive(entry: dict[str, Any]) -> bool | None:
    reviewer_pid = entry.get("reviewer_pid")
    if reviewer_pid is None:
        return None
    try:
        pid = int(reviewer_pid)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return False

    if not psutil.pid_exists(pid):
        return False

    expected_start_time = entry.get("reviewer_process_start_time")
    if expected_start_time is None:
        return True

    try:
        current_start_time = psutil.Process(pid).create_time()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.Error):
        return True

    try:
        expected = float(expected_start_time)
    except (TypeError, ValueError):
        return True

    return abs(current_start_time - expected) <= 1.0


def _review_claim_timestamp(
    pr_state: dict[str, Any],
    *,
    pr_dir: Path | None = None,
    decision: dict[str, Any] | None = None,
) -> str | None:
    status = pr_state.get("review_dispatch_status")
    if status == "review_dispatch_dispatched":
        return pr_state.get("review_dispatched_at")
    if status == "review_dispatch_pending":
        return pr_state.get("review_dispatch_pending_at")
    if status == "review_dispatch_failed":
        return pr_state.get("review_dispatch_failed_at")

    if (
        status == "review_dispatch_completed"
        and pr_dir is not None
        and isinstance(decision, dict)
        and decision.get("decision") == "pending"
    ):
        prompt_path = pr_dir / "review-prompt.md"
        if prompt_path.exists():
            prompt_dt = datetime.fromtimestamp(prompt_path.stat().st_mtime, tz=timezone.utc)
            dispatch_raw = pr_state.get("review_dispatched_at")
            dispatch_dt = parse_iso(dispatch_raw) if dispatch_raw else None
            if dispatch_dt is not None and dispatch_dt > prompt_dt:
                return dispatch_raw
            return prompt_dt.isoformat().replace("+00:00", "Z")

    newest: str | None = None
    newest_dt: datetime | None = None
    for key in (
        "review_dispatched_at",
        "review_dispatch_pending_at",
        "review_dispatch_failed_at",
    ):
        raw = pr_state.get(key)
        if not raw:
            continue
        parsed = parse_iso(raw)
        if parsed is None:
            continue
        if newest_dt is None or parsed > newest_dt:
            newest_dt = parsed
            newest = raw
    return newest


def check_review_liveness(report: Report, repo: RepoInfo, *, now: datetime | None = None) -> None:
    check = f"review-liveness {repo.slug}"
    prs_dir = repo.state_dir / "prs"
    if not prs_dir.exists():
        report.ok(check, "open_claims=0 (no prs dir)")
        return

    if repo.local_issues_enabled:
        _local_repo.skip_review_liveness(report, check)
        return

    ok, open_data, err = run_gh_json(
        ["pr", "list", "-R", repo.slug, "--state", "open", "--json", "number"],
        repo.repo_root,
    )
    if not ok:
        report.anom(check, err)
        return
    open_pr_numbers = {pr["number"] for pr in open_data}

    state_json = repo.state_dir / "state.json"
    state_data: dict[str, Any] = {}
    state_read_error: str | None = None
    if state_json.exists():
        try:
            raw_state = json.loads(state_json.read_text(encoding="utf-8"))
            if isinstance(raw_state, dict):
                state_data = raw_state
        except (OSError, json.JSONDecodeError) as exc:
            state_read_error = str(exc)
    prs_state = state_data.get("prs", {}) if isinstance(state_data, dict) else {}
    if not isinstance(prs_state, dict):
        prs_state = {}

    resolved_now = now if now is not None else datetime.now(timezone.utc)
    open_claims = 0
    escalated_claims = 0
    stale: list[str] = []
    claims: list[tuple[int, int, str]] = []
    for entry in sorted(prs_dir.iterdir()):
        if not entry.is_dir():
            continue
        pr_json = entry / "pr.json"
        if not pr_json.exists():
            continue
        try:
            pr_number = int(entry.name.removeprefix("pr-"))
        except ValueError:
            continue
        if pr_number not in open_pr_numbers:
            continue
        decision_payload = _read_review_decision_payload(entry / "review-decision.json")
        if decision_payload is None:
            is_open = True
        else:
            is_open = decision_payload.get("decision") == "pending"
        if not is_open:
            continue

        pr_state = prs_state.get(str(pr_number), {}) if isinstance(prs_state, dict) else {}
        if not isinstance(pr_state, dict):
            pr_state = {}

        if pr_state.get("status") == "escalated":
            escalated_claims += 1
            continue

        open_claims += 1

        timestamp = _review_claim_timestamp(pr_state, pr_dir=entry, decision=decision_payload)
        claim_time = parse_iso(timestamp)
        if claim_time is None:
            claim_time = datetime.fromtimestamp(entry.stat().st_mtime, tz=timezone.utc)

        age_min = (resolved_now - claim_time).total_seconds() / 60
        age_rounded = round(age_min)

        pid_alive = _reviewer_pid_alive(pr_state)
        reviewer_pid = pr_state.get("reviewer_pid")
        if pid_alive is None:
            pid_label = "pid=None"
        elif reviewer_pid is None:
            pid_label = "pid=None"
        elif pid_alive:
            pid_label = f"pid={reviewer_pid} alive"
        else:
            pid_label = f"pid={reviewer_pid} dead"

        claims.append((pr_number, age_rounded, pid_label))
        if age_min > REVIEW_CLAIM_STALE_MINUTES:
            stale.append(f"{entry.name}: {age_rounded}m {pid_label}")

    facts = f"open_claims={open_claims}"
    if escalated_claims:
        facts += f" escalated={escalated_claims}"
    if open_claims:
        oldest = max(claims, key=lambda c: c[1])
        facts += f" oldest_min={oldest[1]} oldest={oldest[2]}"
    if state_read_error:
        facts += f" (state.json unreadable: {state_read_error})"
    if stale:
        report.anom(
            check,
            f"claim dir(s) {'; '.join(stale)} minutes old "
            f"(threshold={REVIEW_CLAIM_STALE_MINUTES}m) ({facts})",
        )
    else:
        report.ok(check, facts)


def check_dispatch_failures(report: Report, repo: RepoInfo, baseline: datetime) -> None:
    check = f"dispatch-failures {repo.slug}"
    dispatches_dir = repo.state_dir / "dispatches"
    if not dispatches_dir.exists():
        report.ok(check, "scanned=0")
        return

    candidates = list(dispatches_dir.glob("reviews/*.json")) + list(dispatches_dir.glob("*.json"))
    flagged: list[str] = []
    scanned = 0
    for path in candidates:
        try:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        scanned += 1
        error = data.get("error")
        if error is not None and mtime > baseline:
            flagged.append(f"{path.name}: {str(error)[:80]}")

    facts = f"scanned={scanned}"
    if flagged:
        report.anom(check, f"new failures since last beat: {flagged} ({facts})")
    else:
        report.ok(check, facts)


def check_log_freshness(report: Report, repo: RepoInfo, *, now: datetime | None = None) -> None:
    check = f"log-freshness {repo.slug}"
    if repo.retired:
        report.ok(check, "retired; no log-freshness check")
        return
    if _haf is None:
        report.anom(check, _ALARMS_UNAVAILABLE)
        return
    candidates = list(repo.state_dir.glob("*.log"))
    state_json = repo.state_dir / "state.json"
    if state_json.exists():
        candidates.append(state_json)
    candidates.extend(repo.state_dir.glob("*checkpoint*"))
    candidates = [c for c in candidates if c.is_file()]
    freshest = max(candidates, key=lambda p: p.stat().st_mtime) if candidates else None
    _ha.emit(
        report,
        _haf.eval_log_freshness(
            repo.slug,
            freshest.stat().st_mtime if freshest else None,
            freshest.name if freshest else "",
            now if now is not None else datetime.now(timezone.utc),
            LOG_FRESHNESS_STALE_MINUTES,
        ),
    )


def check_loop_pass_freshness(
    report: Report,
    repo: RepoInfo,
    *,
    now: datetime | None = None,
    stale_minutes: int = LOOP_PASS_STALE_MINUTES,
) -> None:
    check = f"loop-pass-freshness {repo.slug}"
    if repo.retired:
        report.ok(check, "retired; no pass-freshness check")
        return
    db_path = repo.state_dir / "events.db"
    if not db_path.exists():
        report.ok(check, "no events.db (fresh install or pre-instrumentation state dir)")
        return

    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error as exc:
        report.anom(check, f"events.db unreadable: {exc}")
        return

    try:
        try:
            table_row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone()
            if table_row is None:
                report.ok(check, "events.db has no events table yet")
                return
            newest_ts = conn.execute(
                "SELECT MAX(ts) FROM events WHERE kind = 'loop_started'"
            ).fetchone()[0]
        except sqlite3.Error as exc:
            report.anom(check, f"events.db unreadable: {exc}")
            return
    finally:
        conn.close()

    if _haf is None:
        report.anom(check, _ALARMS_UNAVAILABLE)
        return
    _ha.emit(
        report,
        _haf.eval_loop_pass_freshness(
            repo.slug,
            newest_ts,
            now if now is not None else datetime.now(timezone.utc),
            stale_minutes,
            marker_hint=str(repo.state_dir / "pending-sync.json"),
        ),
    )


def check_supervisor_venv_refusal(
    report: Report, repos: list[RepoInfo], baseline: datetime
) -> None:
    check = "supervisor-venv-refusal"
    offending: list[str] = []
    for repo in repos:
        db_path = repo.state_dir / "events.db"
        if not db_path.exists():
            continue
        try:
            conn = sqlite3.connect(str(db_path))
        except sqlite3.Error:
            continue
        try:
            rows = conn.execute(
                "SELECT ts FROM events WHERE kind = ?",
                ("venv_editable_anchor_violation",),
            ).fetchall()
        except sqlite3.Error:
            conn.close()
            continue
        conn.close()
        for (ts,) in rows:
            ts_dt = parse_iso(ts)
            if ts_dt is None or ts_dt > baseline:
                offending.append(f"{repo.slug}@{ts}")

    if offending:
        report.anom(
            check,
            f"venv_editable_anchor_violation since last beat: {offending} "
            "(supervisor refused to start -- editable .pth anchor violated, "
            "issue #974)",
        )
    else:
        report.ok(check, f"refusals_since_last_beat=0 repos_scanned={len(repos)}")


def check_merge_flow(
    report: Report,
    repo: RepoInfo,
    prev_repo_state: dict[str, Any],
    new_repo_state: dict[str, Any],
    skip_delta: bool,
) -> None:
    check = f"merge-flow {repo.slug}"
    if repo.local_issues_enabled:
        _local_repo.skip_merge_flow(report, check, prev_repo_state, new_repo_state)
        return

    ok_open, open_data, err_open = run_gh_json(
        ["pr", "list", "-R", repo.slug, "--state", "open", "--json", "number,labels"],
        repo.repo_root,
    )
    if not ok_open:
        report.anom(check, err_open)
        return

    mergequeue_label = get_mergequeue_label(repo.config_path) if repo.config_path else None
    if mergequeue_label:
        mergequeue_count = sum(
            1
            for pr in open_data
            if mergequeue_label in {label["name"] for label in pr.get("labels", [])}
        )
    else:
        mergequeue_count = 0

    merged_args = [
        "pr",
        "list",
        "-R",
        repo.slug,
        "--state",
        "merged",
        "--limit",
        str(MERGED_PR_LOOKBACK_LIMIT),
        "--json",
        "number,mergedAt",
    ]
    ok_merged, merged_data, err_merged = run_gh_json(merged_args, repo.repo_root)
    latest_merged_at: str | None = None
    if ok_merged and merged_data:
        merged_times = [pr["mergedAt"] for pr in merged_data if pr.get("mergedAt")]
        if merged_times:
            latest_merged_at = max(merged_times)

    prev_count = prev_repo_state.get("mergequeue_count")
    prev_streak = prev_repo_state.get("mergequeue_unchanged_streak", 0)
    prev_last_merged = prev_repo_state.get("last_merged_at")

    if skip_delta:
        new_repo_state["mergequeue_count"] = prev_count
        new_repo_state["mergequeue_unchanged_streak"] = prev_streak
        new_repo_state["last_merged_at"] = prev_last_merged
        facts = (
            f"open={len(open_data)} mergequeue={mergequeue_count} "
            f"unchanged_streak={prev_streak}{DELTA_SKIP_SUFFIX}"
        )
        if not ok_merged:
            facts += f" (merged-pr lookup degraded: {err_merged})"
        report.ok(check, facts)
        return

    unchanged = prev_count is not None and prev_count == mergequeue_count
    merged_since_last_beat = latest_merged_at is not None and (
        prev_last_merged is None or latest_merged_at > prev_last_merged
    )
    new_streak = prev_streak + 1 if unchanged else 0

    new_repo_state["mergequeue_count"] = mergequeue_count
    new_repo_state["mergequeue_unchanged_streak"] = new_streak
    new_repo_state["last_merged_at"] = latest_merged_at or prev_last_merged

    facts = f"open={len(open_data)} mergequeue={mergequeue_count} unchanged_streak={new_streak}"
    if not ok_merged:
        facts += f" (merged-pr lookup degraded: {err_merged})"

    if (
        mergequeue_count > 0
        and new_streak >= MERGEQUEUE_STALL_BEATS
        and not merged_since_last_beat
    ):
        report.anom(
            check,
            f"mergequeue count stuck for {new_streak} beats "
            f"(threshold={MERGEQUEUE_STALL_BEATS}) with no merge since last beat ({facts})",
        )
    else:
        report.ok(check, facts)


def check_stale_open_issue_mentions(report: Report, repo: RepoInfo) -> None:
    check = f"stale-open-issue-mentions {repo.slug}"
    if repo.local_issues_enabled:
        report.ok(check, LOCAL_ONLY_SKIP_DETAIL)
        return

    ok_open, open_data, err_open = run_gh_json(
        [
            "issue",
            "list",
            "-R",
            repo.slug,
            "--state",
            "open",
            "--json",
            "number,labels",
            "--limit",
            str(ISSUE_LIST_LIMIT),
        ],
        repo.repo_root,
    )
    if not ok_open:
        report.anom(check, err_open)
        return
    open_labels: dict[int, set[str]] = {
        issue["number"]: {label["name"] for label in issue.get("labels", [])}
        for issue in open_data
    }

    ok_merged, merged_data, err_merged = run_gh_json(
        [
            "pr",
            "list",
            "-R",
            repo.slug,
            "--state",
            "merged",
            "--limit",
            str(STALE_MENTION_PR_LOOKBACK_LIMIT),
            "--json",
            "number,headRefName,title,body,closingIssuesReferences,mergedAt,author",
        ],
        repo.repo_root,
    )
    if not ok_merged:
        report.anom(check, err_merged)
        return

    ok_commits, commits, err_commits = get_merged_commit_messages(
        repo.repo_root, STALE_MENTION_COMMIT_LOOKBACK
    )

    config, config_err = load_orchestrator_config(repo.config_path)
    managed_labels = parked_label_names(config.get("heartbeat")) | lifecycle_label_names(
        config.get("labels")
    )

    mentions: dict[int, list[str]] = {}
    excluded_counts = {"refs": 0, "bots": 0}

    def record(number: int, evidence: str, excluded: str | None = None) -> None:
        if number not in open_labels:
            return
        if excluded is not None:
            excluded_counts[excluded] += 1
            return
        mentions.setdefault(number, []).append(evidence)

    for pr in merged_data:
        pr_number = pr.get("number")
        bot = pr_author_is_bot(pr.get("author"))
        branch = str(pr.get("headRefName") or "")
        branch_issue = _branch_issue_number(branch)
        if branch_issue is not None:
            record(
                branch_issue,
                f"PR #{pr_number} branch {branch!r}",
                "bots" if bot else None,
            )
        text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
        for number, non_closing in issue_mention_occurrences(text):
            record(
                number,
                f"PR #{pr_number} title/body",
                "bots" if bot else ("refs" if non_closing else None),
            )

    for sha, message in commits:
        for number, non_closing in issue_mention_occurrences(message):
            record(number, f"commit {sha}", "refs" if non_closing else None)

    label_exempt = {
        number
        for number in mentions
        if mention_exempt_by_label(open_labels[number], managed_labels)
    }
    for number in label_exempt:
        del mentions[number]

    facts = (
        f"open={len(open_labels)} merged_prs_scanned={len(merged_data)} "
        f"commits_scanned={len(commits)} excluded_refs={excluded_counts['refs']} "
        f"excluded_labels={len(label_exempt)} excluded_bots={excluded_counts['bots']}"
    )
    if not ok_commits:
        facts += f" (commit-message scan degraded: {err_commits})"
    if config_err is not None:
        facts += f" (config load degraded: {config_err})"

    if not mentions:
        report.ok(check, f"stale_mentions=0 ({facts})")
        return

    matched_numbers = sorted(mentions)
    shown = matched_numbers[:STALE_MENTION_REPORT_CAP]
    detail_parts = [f"#{n} ({mentions[n][0]})" for n in shown]
    if len(matched_numbers) > STALE_MENTION_REPORT_CAP:
        detail_parts.append(f"+{len(matched_numbers) - STALE_MENTION_REPORT_CAP} more")

    report.anom(
        check,
        f"{len(matched_numbers)} open issue(s) referenced by merged work with no closure "
        f"path: {'; '.join(detail_parts)} ({facts})",
    )


def check_github_rate(report: Report, any_repo_root: Path) -> None:
    check = "github-rate"
    ok, data, err = run_gh_json(["api", "rate_limit"], any_repo_root)
    if not ok:
        report.anom(check, err)
        return
    try:
        remaining = data["resources"]["graphql"]["remaining"]
    except (KeyError, TypeError):
        report.anom(check, f"unexpected rate_limit payload shape: {str(data)[:150]}")
        return

    facts = f"graphql_remaining={remaining}"
    if remaining < GRAPHQL_RATE_LIMIT_MIN_REMAINING:
        report.anom(
            check,
            f"graphql remaining below threshold={GRAPHQL_RATE_LIMIT_MIN_REMAINING} ({facts})",
        )
    else:
        report.ok(check, facts)


def _volume_label(anchor: str) -> str:
    stripped = anchor.rstrip("\\/")
    return stripped if stripped else anchor


def check_disk_space(report: Report, repos: list[RepoInfo]) -> None:
    candidates: list[Path] = [repo.state_dir for repo in repos]
    candidates.append(fleet_dir())
    volumes: dict[str, Path] = {}
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        anchor = resolved.anchor or str(resolved)
        volumes.setdefault(anchor, resolved)

    for anchor, sample_path in volumes.items():
        check = f"disk-space {_volume_label(anchor)}"
        try:
            usage = shutil.disk_usage(str(sample_path))
        except OSError as exc:
            report.anom(check, f"cannot stat volume {anchor}: {exc}")
            continue
        free = usage.free
        total = usage.total
        ratio = free / total if total > 0 else 0.0
        free_gb = free / 1024**3
        total_gb = total / 1024**3
        facts = f"free={free_gb:.1f}GB ({ratio * 100:.1f}%) total={total_gb:.1f}GB"
        if free < DISK_FREE_ANOMALY_BYTES or ratio < DISK_FREE_ANOMALY_RATIO:
            report.anom(
                check,
                f"free space below hard threshold (free={free_gb:.1f}GB/"
                f"{ratio * 100:.1f}%, anomaly below "
                f"{DISK_FREE_ANOMALY_BYTES / 1024**3:.0f}GB or "
                f"{DISK_FREE_ANOMALY_RATIO * 100:.0f}%) ({facts})",
            )
        elif free < DISK_FREE_WARN_BYTES or ratio < DISK_FREE_WARN_RATIO:
            report.warn(
                check,
                f"free space below soft threshold (free={free_gb:.1f}GB/"
                f"{ratio * 100:.1f}%, warn below "
                f"{DISK_FREE_WARN_BYTES / 1024**3:.0f}GB or "
                f"{DISK_FREE_WARN_RATIO * 100:.0f}%) ({facts})",
            )
        else:
            report.ok(check, facts)


def check_runners(report: Report) -> None:
    check = "runners"
    if sys.platform != "win32":
        report.ok(check, f"skipped on {sys.platform} (schtasks is Windows-only)")
        return
    try:
        proc = subprocess.run(
            ["schtasks", "/query", "/tn", FLEET_TASK_NAME, "/fo", "LIST", "/v"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GH_TIMEOUT_SECONDS,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        report.anom(check, f"schtasks failed to run: {exc}")
        return

    if proc.returncode != 0:
        stderr = proc.stderr.strip().replace("\n", " ")[:150]
        report.anom(
            check, f"scheduled task {FLEET_TASK_NAME!r} not found or query failed: {stderr}"
        )
        return

    last_result: int | None = None
    for line in proc.stdout.splitlines():
        if line.strip().startswith("Last Result:"):
            raw = line.split(":", 1)[1].strip()
            try:
                last_result = int(raw)
            except ValueError:
                last_result = None
            break

    if last_result is None:
        report.anom(check, "could not parse 'Last Result' from schtasks output")
        return

    facts = f"task={FLEET_TASK_NAME} last_result={last_result}"
    if last_result not in SCHTASKS_OK_RESULT_CODES:
        report.anom(
            check,
            f"last run result {last_result} not in OK set {sorted(SCHTASKS_OK_RESULT_CODES)} ({facts})",
        )
    else:
        report.ok(check, facts)


def check_supervisor_heartbeat(report: Report) -> None:
    check = "supervisor-heartbeat"
    path = fleet_dir() / SUPERVISOR_HEARTBEAT_FILENAME
    if not path.exists():
        report.anom(
            check,
            f"no {SUPERVISOR_HEARTBEAT_FILENAME} found under {fleet_dir()} "
            "(supervisor has never started, or the heartbeat was wiped)",
        )
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        report.anom(check, f"{SUPERVISOR_HEARTBEAT_FILENAME} unreadable: {exc}")
        return
    if _haf is None:
        report.anom(check, _ALARMS_UNAVAILABLE)
        return
    _ha.emit(report, _haf.eval_supervisor_heartbeat(data, datetime.now(timezone.utc)))


def check_wedge_kill_loop(report: Report) -> None:
    check = "supervisor-wedge-kill-loop"
    db_path = fleet_dir() / "events.db"
    if not db_path.exists():
        report.ok(check, "no fleet events.db yet (supervisor has never logged an event)")
        return

    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error as exc:
        report.anom(check, f"cannot check for wedge-kill loop: fleet events.db unreadable: {exc}")
        return

    try:
        try:
            table_row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone()
            if table_row is None:
                report.ok(check, "fleet events.db has no events table yet")
                return
            rows = conn.execute(
                "SELECT ts FROM events WHERE kind = ?",
                (SUPERVISOR_WEDGE_LOOP_EVENT_KIND,),
            ).fetchall()
        except sqlite3.Error as exc:
            report.anom(
                check, f"cannot check for wedge-kill loop: fleet events.db unreadable: {exc}"
            )
            return
    finally:
        conn.close()

    if _haf is None:
        report.anom(check, _ALARMS_UNAVAILABLE)
        return
    _ha.emit(
        report,
        _haf.eval_wedge_kill_loop(
            [ts for (ts,) in rows],
            datetime.now(timezone.utc),
            SUPERVISOR_WEDGE_LOOP_LOOKBACK_HOURS,
        ),
    )


def _foreman_dirs() -> list[Path]:
    root = fleet_dir() / FOREMEN_DIRNAME
    try:
        return sorted(
            entry
            for entry in root.iterdir()
            if entry.is_dir() and FOREMAN_NAME_PATTERN.match(entry.name)
        )
    except OSError:
        return []


def _foreman_global_config() -> tuple[bool, float]:
    cfg, _err = load_orchestrator_config(fleet_dir() / FLEET_GLOBAL_CONFIG_FILENAME)
    section = cfg.get("foreman") if isinstance(cfg, dict) else None
    if not isinstance(section, dict):
        return True, float(FOREMAN_PASS_INTERVAL_DEFAULT_MINUTES)
    try:
        interval = float(
            section.get("pass_interval_minutes") or FOREMAN_PASS_INTERVAL_DEFAULT_MINUTES
        )
    except (TypeError, ValueError):
        interval = float(FOREMAN_PASS_INTERVAL_DEFAULT_MINUTES)
    enabled = section.get("enabled", True)
    return bool(enabled), max(interval, 0.0) or float(FOREMAN_PASS_INTERVAL_DEFAULT_MINUTES)


def _foreman_state(fdir: Path) -> dict[str, Any]:
    try:
        data = json.loads((fdir / FOREMAN_STATE_FILENAME).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _foreman_turn_bound(fdir: Path) -> int | None:
    try:
        data = yaml.safe_load((fdir / FOREMAN_CHARTER_FILENAME).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    bounds = data.get("bounds") if isinstance(data, dict) else None
    bound = bounds.get("max_turns_per_day") if isinstance(bounds, dict) else None
    return bound if isinstance(bound, int) else None


def _foreman_turn_tokens(fdir: Path) -> list[int] | None:
    db_path = fdir / "events.db"
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error:
        return None
    try:
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone()
            if table is None:
                return []
            rows = conn.execute(
                "SELECT payload FROM events WHERE kind = ? ORDER BY id ASC",
                (FOREMAN_TURN_COMPLETED_KIND,),
            ).fetchall()
        except sqlite3.Error:
            return None
    finally:
        conn.close()
    totals: list[int] = []
    for (payload,) in rows:
        try:
            data = json.loads(payload) if isinstance(payload, str) else {}
        except json.JSONDecodeError:
            data = {}
        tokens = 0
        if isinstance(data, dict):
            for key in ("input_tokens", "output_tokens"):
                value = data.get(key)
                if isinstance(value, (int, float)):
                    tokens += int(value)
        totals.append(tokens)
    return totals


def _foreman_newest_pass_ts() -> str | None:
    db_path = fleet_dir() / "events.db"
    if not db_path.exists():
        return None
    try:
        conn = sqlite3.connect(str(db_path))
    except sqlite3.Error:
        return None
    try:
        try:
            table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
            ).fetchone()
            if table is None:
                return None
            row = conn.execute(
                "SELECT MAX(ts) FROM events WHERE kind = ?",
                (FOREMAN_PASS_COMPLETED_KIND,),
            ).fetchone()
        except sqlite3.Error:
            return None
    finally:
        conn.close()
    return row[0] if row and isinstance(row[0], str) else None


def check_foremen(report: Report, *, now: datetime | None = None) -> None:
    check = "foremen"
    now = now or datetime.now(timezone.utc)
    foremen = _foreman_dirs()
    if not foremen:
        report.ok(check, "no foremen under foremen/ — foreman checks skipped")
        return
    if _ha is None or _haff is None:
        report.anom(check, _ALARMS_UNAVAILABLE)
        return
    enabled, interval = _foreman_global_config()
    for fdir in foremen:
        name = fdir.name
        data = _foreman_state(fdir)
        state = data.get("state") if isinstance(data.get("state"), str) else "unknown"
        reasons = [r for r in (data.get("degraded_reasons") or []) if isinstance(r, str)]
        turns_today = data.get("turns_today")
        turns_today = turns_today if isinstance(turns_today, int) else 0
        turns_today_date = data.get("turns_today_date")
        turns_today_date = turns_today_date if isinstance(turns_today_date, str) else ""

        tokens = _foreman_turn_tokens(fdir)
        _ha.emit(report, _haff.eval_foreman_turn_tokens(name, tokens or []))
        _ha.emit(
            report,
            _haff.eval_foreman_turns_per_day(
                name, turns_today, turns_today_date, _foreman_turn_bound(fdir), now
            ),
        )
        _ha.emit(report, _haff.eval_foreman_breaker(name, reasons))
        _ha.emit(report, _haff.eval_foreman_state(name, state, reasons))

    if not enabled:
        report.ok(
            "foreman-pass-freshness",
            "foreman.enabled is false — the pass is off by config",
        )
        return
    if (fleet_dir() / FLEET_PAUSE_FILENAME).exists():
        report.ok(
            "foreman-pass-freshness",
            f"fleet paused ({FLEET_PAUSE_FILENAME} present) — the pass is held",
        )
        return
    _ha.emit(
        report,
        _haff.eval_foreman_pass_freshness(_foreman_newest_pass_ts(), interval, now),
    )


def check_notify_digest_freshness(report: Report, *, now: datetime | None = None) -> None:
    if _ndc is None or _ndh is None:
        report.warn(
            "notify-digest", "check unavailable: charlie_work.notify_digest_check not importable"
        )
        return
    try:
        _ndh.check_notify_digest_freshness(
            report,
            now=now if now is not None else datetime.now(timezone.utc),
            ndc=_ndc,
            fleet_dir=fleet_dir(),
            parse_iso=parse_iso,
            stale_hours=NOTIFY_DIGEST_STALE_HOURS,
        )
    except Exception as exc:
        report.warn("notify-digest", f"check failed unexpectedly: {exc!r}")


def main() -> int:
    now = datetime.now(timezone.utc)

    suppressions, suppression_err = load_suppression_registry(suppression_registry_path())
    report = Report(suppressions=suppressions, now=now)
    if suppression_err:
        report.anom("suppression-registry", suppression_err)

    repos, load_err = load_repos()
    if load_err:
        report.anom("fleet-registry", load_err)
        print("\n".join(report.lines))
        return 1

    prev_state = load_state()
    prev_last_beat_at = parse_iso(prev_state.get("last_beat_at"))
    baseline = prev_last_beat_at or (now - timedelta(minutes=LOG_FRESHNESS_STALE_MINUTES))
    skip_delta = prev_last_beat_at is not None and (now - prev_last_beat_at) < timedelta(
        minutes=MIN_BEAT_INTERVAL_MINUTES
    )

    new_state: dict[str, Any] = {
        "last_beat_at": now.isoformat(),
        "repos": {},
    }

    blocked_by_repo: dict[str, set[int]] = {}
    blocked_err = ""
    active_repos = [repo for repo in repos if not repo.retired]
    if active_repos:
        blocked_by_repo, blocked_err = get_blocked_issue_numbers(active_repos[0].repo_root)

    for repo in repos:
        if repo.retired:
            report.ok(f"retired {repo.slug}", "retired; per-repo checks skipped")
            continue
        prev_repo_state = prev_state.get("repos", {}).get(repo.slug, {})
        new_repo_state: dict[str, Any] = {}
        check_orchestrator_config(report, repo)
        check_dispatch_coverage(
            report,
            repo,
            prev_repo_state,
            new_repo_state,
            skip_delta,
            blocked_by_repo.get(repo.slug),
            blocked_err,
            now=now,
        )
        check_armable_backlog(report, repo, blocked_by_repo.get(repo.slug), blocked_err)
        check_review_liveness(report, repo, now=now)
        check_dispatch_failures(report, repo, baseline)
        check_error_events(report, repo, baseline)
        check_warning_events(report, repo, baseline)
        check_infra_blocked_events(report, repo, baseline)
        check_draft_pr_blocked_events(report, repo, baseline)
        check_ci_headroom_unavailable(report, repo, baseline)
        check_local_lane_kill_switch_stalled(report, repo, baseline)
        check_mergequeue_stalled(report, repo, baseline)
        check_log_freshness(report, repo, now=now)
        check_loop_pass_freshness(report, repo, now=now)
        check_merge_flow(report, repo, prev_repo_state, new_repo_state, skip_delta)
        check_stale_open_issue_mentions(report, repo)
        new_state["repos"][repo.slug] = new_repo_state

    if repos:
        check_github_rate(report, repos[0].repo_root)
    else:
        report.anom("github-rate", "no repos registered, cannot resolve a cwd for gh")

    check_disk_space(report, repos)
    check_runners(report)
    check_supervisor_venv_refusal(report, repos, baseline)
    check_supervisor_heartbeat(report)
    check_wedge_kill_loop(report)
    check_foremen(report, now=now)
    check_notify_digest_freshness(report, now=now)

    save_state(new_state)

    summary = report.suppression_summary()
    if summary is not None:
        report.ok("suppressions", summary)

    print("\n".join(report.lines))
    return 1 if report.anomaly else 0


if __name__ == "__main__":
    sys.exit(main())
