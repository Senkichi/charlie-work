from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .checks import _run_id_from_link
from .config import OrchestratorConfig
from .github import GitHubError, label_names
from .host import current as _host_current
from .infra_rerun_refusal import is_rerun_already_running
from .local_work_park import publishes_pull_requests
from .queue_bot import is_queue_bot_pr
from .reconcile import _latest_check_runs_by_name, _normalize_reconcile_pr
from .state import load_state, load_state_locked, state_lock

logger = logging.getLogger(__name__)

STATE_KEY = "aggregate_job_heal"
SOURCE_MERGEQUEUE = "mergequeue"
SOURCE_QUEUE_BOT_DRAFT = "queue_bot_draft"

TIMEOUT_MESSAGE = "exceeded the maximum execution time"

MAX_RERUN_CALLS = 3
_KEEP_RUNS = 200
_PAGE_SIZE = 100
_MAX_PAGES = 10


@dataclass(frozen=True)
class QueuePr:
    number: int
    head_sha: str
    source: str


@dataclass(frozen=True)
class CancelledCheck:
    check_name: str
    check_run_id: int
    run_id: int


def queue_prs(prs: Iterable[Mapping[str, Any]], config: OrchestratorConfig) -> tuple[QueuePr, ...]:
    label = config.auto_merge.mergequeue_label
    found: list[QueuePr] = []
    for pr in prs:
        if str(pr.get("state") or "").upper() != "OPEN":
            continue
        number, head_sha = pr.get("number"), pr.get("headRefOid")
        if number is None or not head_sha:
            continue
        if is_queue_bot_pr(dict(pr), config):
            source = SOURCE_QUEUE_BOT_DRAFT
        elif label and label in label_names(dict(pr)):
            source = SOURCE_MERGEQUEUE
        else:
            continue
        found.append(QueuePr(int(number), str(head_sha), source))
    return tuple(found)


def cancelled_required_checks(
    check_runs: Iterable[Mapping[str, Any]], required: Iterable[str]
) -> tuple[CancelledCheck, ...]:
    latest = _latest_check_runs_by_name([dict(run) for run in check_runs])
    found: list[CancelledCheck] = []
    for name in dict.fromkeys(required):
        run = latest.get(name)
        if run is None or run.get("status") != "completed" or run.get("conclusion") != "cancelled":
            continue
        check_run_id = run.get("id")
        run_id = _run_id_from_link(run.get("details_url"))
        if isinstance(check_run_id, bool) or not isinstance(check_run_id, int) or run_id is None:
            continue
        found.append(CancelledCheck(name, check_run_id, run_id))
    return tuple(found)


def is_timeout_cancel(annotations: Iterable[Any]) -> bool:
    return any(
        TIMEOUT_MESSAGE in str(annotation.get("message") or "").lower()
        for annotation in annotations
        if isinstance(annotation, Mapping)
    )


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def rerun_allowed(entry: Any) -> bool:
    if not isinstance(entry, Mapping):
        return True
    if entry.get("triggered"):
        return False
    return _as_int(entry.get("calls")) < MAX_RERUN_CALLS


def _section(state: Mapping[str, Any]) -> dict[str, Any]:
    section = state.get(STATE_KEY)
    return dict(section) if isinstance(section, dict) else {}


def _stamp(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def is_due(state: Mapping[str, Any], now: datetime) -> bool:
    raw = _section(state).get("next_due_at")
    if not raw:
        return True
    try:
        due = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return True
    return now >= (due if due.tzinfo else due.replace(tzinfo=UTC))


def armed(state: Mapping[str, Any], next_due_at: datetime) -> dict[str, Any]:
    return {**state, STATE_KEY: {**_section(state), "next_due_at": _stamp(next_due_at)}}


def with_attempt(
    state: Mapping[str, Any], run_id: int, *, pr_number: int, triggered: bool, at: datetime
) -> dict[str, Any]:
    section = _section(state)
    reruns = dict(section["reruns"]) if isinstance(section.get("reruns"), dict) else {}
    previous = reruns.get(str(run_id))
    previous = previous if isinstance(previous, Mapping) else {}
    reruns[str(run_id)] = {
        "calls": _as_int(previous.get("calls")) + 1,
        "triggered": bool(triggered or previous.get("triggered")),
        "pr_number": pr_number,
        "at": _stamp(at),
    }
    if len(reruns) > _KEEP_RUNS:
        newest = sorted(reruns, key=_as_int)[-_KEEP_RUNS:]
        reruns = {key: reruns[key] for key in newest}
    return {**state, STATE_KEY: {**section, "reruns": reruns}}


def _open_prs(gh: Any) -> list[dict[str, Any]]:
    prs: list[dict[str, Any]] = []
    for page in range(1, _MAX_PAGES + 1):
        result = gh.run(
            [
                "api",
                f"repos/{{owner}}/{{repo}}/pulls?state=open&per_page={_PAGE_SIZE}&page={page}",
            ],
            json_output=True,
        )
        if not isinstance(result, list):
            raise GitHubError(
                f"aggregate heal: `gh api pulls?state=open` returned {type(result).__name__}, "
                "not a list"
            )
        prs.extend(_normalize_reconcile_pr(pr) for pr in result)
        if len(result) < _PAGE_SIZE:
            break
    return prs


def _rerun_failed_jobs(gh: Any, run_id: int) -> tuple[bool, str | None]:
    result = gh.workflow_run_command(run_id, "rerun_failed")
    if result.ok:
        return True, None
    return False, result.error or f"gh run rerun {run_id} exited {result.returncode}"


def _record_attempt(
    app: Any,
    pr: QueuePr,
    run_id: int,
    checks: list[CancelledCheck],
    *,
    error: str | None,
    now: datetime,
) -> None:
    payload: dict[str, Any] = {
        "pr_number": pr.number,
        "head_sha": pr.head_sha,
        "run_id": run_id,
        "source": pr.source,
        "checks": [check.check_name for check in checks],
        "check_run_ids": [check.check_run_id for check in checks],
    }
    state_file = app.paths.state_file
    with state_lock(state_file):
        state = load_state(state_file)
        state = with_attempt(state, run_id, pr_number=pr.number, triggered=error is None, at=now)
        if error is None:
            state = app.write_gate.record_event(
                state,
                "aggregate_job_rerun_triggered",  # event-consumer: audit-only -- the rerun IS the remedy; a wedge that repeats stays visible through mergequeue_stalled
                payload,
            )
        else:
            state = app.write_gate.record_event(
                state,
                "aggregate_job_rerun_failed",  # event-consumer: audit-only -- bounded by MAX_RERUN_CALLS; the stuck PR still surfaces through mergequeue_stalled
                {**payload, "stage": "rerun", "error": error},
            )
        app.write_gate.save_state(state)


def heal_wedged_aggregates(app: Any, *, now: datetime | None = None) -> int:
    cfg = app.config.auto_merge
    required = tuple(cfg.required_checks)
    interval = cfg.aggregate_heal_interval_minutes
    if interval <= 0 or not required or app.dry_run:
        return 0
    if not (cfg.mergequeue_label or cfg.queue_bot_login) or not publishes_pull_requests(app.gh):
        return 0

    moment = now if now is not None else _host_current().clock.now()
    state_file = app.paths.state_file
    with state_lock(state_file):
        state = load_state(state_file)
        if not is_due(state, moment):
            return 0
        app.write_gate.save_state(armed(state, moment + timedelta(minutes=interval)))

    triggered = 0
    handled_runs: set[int] = set()
    for pr in queue_prs(_open_prs(app.gh), app.config):
        check_runs = app.gh.commit_check_runs(pr.head_sha)
        if check_runs is None:
            continue
        timed_out = [
            check
            for check in cancelled_required_checks(check_runs, required)
            if is_timeout_cancel(app.gh.check_run_annotations(check.check_run_id))
        ]
        for run_id in sorted({check.run_id for check in timed_out} - handled_runs):
            handled_runs.add(run_id)
            entry = (
                load_state_locked(state_file).get(STATE_KEY, {}).get("reruns", {}).get(str(run_id))
            )
            if not rerun_allowed(entry):
                continue
            accepted, error = _rerun_failed_jobs(app.gh, run_id)
            if error is not None and is_rerun_already_running(error):
                logger.info(
                    "aggregate job heal: rerun of run %s deferred, still in progress (PR #%s)",
                    run_id,
                    pr.number,
                )
                continue
            _record_attempt(
                app,
                pr,
                run_id,
                [check for check in timed_out if check.run_id == run_id],
                error=error,
                now=moment,
            )
            triggered += int(accepted)
    return triggered


def heal_best_effort(app: Any, *, now: datetime | None = None) -> int:
    try:
        return heal_wedged_aggregates(app, now=now)
    except Exception as exc:  # noqa: BLE001 - advisory path: nothing may escape
        logger.warning("aggregate job heal failed: %s", exc)
        app.write_gate.log_event(
            kind="aggregate_job_rerun_failed",  # event-consumer: audit-only -- pass-level failure; the cadence re-arms and the stuck PR surfaces through mergequeue_stalled
            payload={"stage": "pass", "error": f"{type(exc).__name__}: {exc}"},
        )
        return 0
