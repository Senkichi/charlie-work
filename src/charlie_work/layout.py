from __future__ import annotations

from pathlib import Path

from .fleet_paths import fleet_dir

DEFAULT_STATE_DIR = ".var/charlie-work"

STATE_FILENAME = "state.json"
STATUS_SNAPSHOT_FILENAME = "status-snapshot.json"
SUPERVISOR_LOCK_FILENAME = "supervisor.lock"
PENDING_SYNC_FILENAME = "pending-sync.json"
SELF_DEPLOY_FAILURE_STATE_FILENAME = "self-deploy-failures.json"
ZERO_PASS_STREAK_STATE_FILENAME = "zero-pass-streak.json"
DISPATCH_DEFERRAL_STREAK_FILENAME = "dispatch-deferral-streaks.json"
QUEUE_SYNC_COVERAGE_CACHE_FILENAME = "queue-sync-coverage-cache.json"
HTTP_ETAG_CACHE_FILENAME = "http-etag-cache.json"
ISSUE_STATE_UNRESOLVED_FILENAME = "issue-state-unresolved.json"
WORKER_SELECTION_ANSWER_FILENAME = "worker-selection-answer.json"

ISSUES_DIRNAME = "issues"
PRS_DIRNAME = "prs"
LOGS_DIRNAME = "logs"
DISPATCHES_DIRNAME = "dispatches"
SESSIONS_DIRNAME = "sessions"
REVIEWS_DIRNAME = "reviews"
WORKTREES_DIRNAME = "worktrees"
NOTIFY_DIRNAME = "notify"
NOTIFY_DIGEST_FILENAME = "digest.jsonl"
SESSION_MANIFEST_FILENAME = "session-manifest.json"
SESSION_RESULTS_FILENAME = "session-results.json"

GH_CONFIG_DIRNAME = "gh-config"

WORKER_TMP_DIRNAME = "worker-tmp"

_VAR_DIRNAME = ".var"

_ENFORCED_DIRNAMES = (
    WORKTREES_DIRNAME,
    SESSIONS_DIRNAME,
    GH_CONFIG_DIRNAME,
    WORKER_TMP_DIRNAME,
    _VAR_DIRNAME,
)


def default_state_root(repo_root: Path) -> Path:
    return repo_root / _VAR_DIRNAME / Path(DEFAULT_STATE_DIR).name


def state_file_path(state_root: Path) -> Path:
    return state_root / STATE_FILENAME


def status_snapshot_path(state_root: Path) -> Path:
    return state_root / STATUS_SNAPSHOT_FILENAME


def supervisor_lock_path(state_root: Path) -> Path:
    return state_root / SUPERVISOR_LOCK_FILENAME


def pending_sync_path(state_root: Path) -> Path:
    return state_root / PENDING_SYNC_FILENAME


def self_deploy_failure_state_path(state_root: Path) -> Path:
    return state_root / SELF_DEPLOY_FAILURE_STATE_FILENAME


def dispatch_deferral_streak_path(state_root: Path) -> Path:
    return state_root / DISPATCH_DEFERRAL_STREAK_FILENAME


def zero_pass_streak_state_path(state_root: Path) -> Path:
    return state_root / ZERO_PASS_STREAK_STATE_FILENAME


def queue_sync_coverage_cache_path(state_root: Path) -> Path:
    return state_root / QUEUE_SYNC_COVERAGE_CACHE_FILENAME


def http_etag_cache_path(state_root: Path) -> Path:
    return state_root / HTTP_ETAG_CACHE_FILENAME


def issue_state_unresolved_path(state_root: Path) -> Path:
    return state_root / ISSUE_STATE_UNRESOLVED_FILENAME


def worker_selection_answer_path(state_root: Path) -> Path:
    return state_root / WORKER_SELECTION_ANSWER_FILENAME


def worktrees_dir(state_root: Path) -> Path:
    return state_root / WORKTREES_DIRNAME


def dispatches_dir(state_root: Path) -> Path:
    return state_root / DISPATCHES_DIRNAME


def sessions_dir_default(state_root: Path) -> Path:
    return dispatches_dir(state_root) / SESSIONS_DIRNAME


def reviews_dir_default(state_root: Path) -> Path:
    return dispatches_dir(state_root) / REVIEWS_DIRNAME


def session_manifest_default(state_root: Path) -> Path:
    return dispatches_dir(state_root) / SESSION_MANIFEST_FILENAME


def session_results_default(state_root: Path) -> Path:
    return dispatches_dir(state_root) / SESSION_RESULTS_FILENAME


def notify_digest_default(state_root: Path) -> Path:
    return state_root / NOTIFY_DIRNAME / NOTIFY_DIGEST_FILENAME


def resolve_state_child(value: str, *, repo_root: Path, default: Path) -> Path:
    if not value:
        return default
    candidate = Path(value)
    return candidate if candidate.is_absolute() else repo_root / candidate


def gh_config_dir(target_path: Path) -> Path:
    return target_path / _VAR_DIRNAME / GH_CONFIG_DIRNAME


def worker_tmp_dir(target_path: Path) -> Path:
    return target_path / _VAR_DIRNAME / WORKER_TMP_DIRNAME


GLOBAL_CONFIG_FILENAME = "config.yaml"
FLEET_REGISTRY_FILENAME = "fleet.json"
FLEET_LOCK_FILENAME = "fleet.lock"
GITHUB_BUDGET_FILENAME = "github-budget.json"
FLEET_LOCK_HOLDER_FILENAME = "fleet.lock.holder"
FLEET_SUPERVISOR_LOCK_FILENAME = "fleet-supervisor.lock"
FLEET_STOP_REQUEST_FILENAME = "fleet-stop-request.json"
FLEET_PAUSE_FILENAME = "fleet-pause.json"
FOREMEN_DIRNAME = "foremen"
DASHBOARD_DB_FILENAME = "dashboard.db"
NOTIFY_HEALTH_STATE_FILENAME = "notify_health_state.json"
CAPACITY_STARVATION_STATE_FILENAME = "capacity_starvation_state.json"
CONFIG_RETIREMENT_STATE_FILENAME = "config_retirement_state.json"

_FILENAME_EXCLUSIONS = (GLOBAL_CONFIG_FILENAME,)


def global_config_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / GLOBAL_CONFIG_FILENAME


def fleet_registry_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / FLEET_REGISTRY_FILENAME


def github_budget_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / GITHUB_BUDGET_FILENAME


def fleet_lock_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / FLEET_LOCK_FILENAME


def fleet_lock_holder_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / FLEET_LOCK_HOLDER_FILENAME


def fleet_supervisor_lock_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / FLEET_SUPERVISOR_LOCK_FILENAME


def fleet_stop_request_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / FLEET_STOP_REQUEST_FILENAME


def fleet_pause_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / FLEET_PAUSE_FILENAME


def dashboard_db_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / DASHBOARD_DB_FILENAME


def notify_health_state_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / NOTIFY_HEALTH_STATE_FILENAME


def capacity_starvation_state_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / CAPACITY_STARVATION_STATE_FILENAME


def config_retirement_state_path(override: str | None = None) -> Path:
    return fleet_dir(override=override) / CONFIG_RETIREMENT_STATE_FILENAME
