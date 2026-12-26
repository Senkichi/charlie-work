from __future__ import annotations

import datetime
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from .atomic_write import write_json_atomic
from .config_validation import AtLeastOne, Typed
from .fleet_paths import warn_fleet_dir_virtualization_on_write
from . import layout
from .instrumentation import log_event
from .notify import AttentionEntry
from .state import utc_now

logger = logging.getLogger(__name__)

CAPACITY_STARVATION_ESCALATION_KIND = "runner_capacity_starvation_escalation"


@dataclass(frozen=True)
class RunnerCapacityEscalationConfig:
    enabled: Annotated[bool, Typed] = True
    starvation_escalation_minutes: Annotated[int, Typed, AtLeastOne] = 15


def _starved_repos_from_plan(plan: Any) -> list[dict[str, Any]]:
    targets = tuple(getattr(plan, "targets", ()) or ())
    if not targets:
        return []
    spare_budget = getattr(plan, "budget", 0) - sum(getattr(t, "running", 0) for t in targets)
    if spare_budget <= 0:
        return []
    starved = [
        {
            "repo": t.repo,
            "demand": t.demand,
            "capacity": t.capacity,
            "running": t.running,
            "spare_budget": spare_budget,
        }
        for t in targets
        if t.demand > t.capacity
    ]
    starved.sort(key=lambda s: s["repo"])
    return starved


def _load_capacity_starvation_state(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, LookupError, ValueError, OSError):
        logger.warning("Capacity starvation state %s unreadable; starting fresh", path)
        return {}
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, dict):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for repo, entry in repos.items():
        if not isinstance(entry, dict) or not isinstance(repo, str):
            continue
        since = entry.get("starved_since")
        if not isinstance(since, str):
            continue
        cleaned[repo] = {"starved_since": since, "escalated": bool(entry.get("escalated"))}
    return cleaned


def _save_capacity_starvation_state(path: Path, repos: dict[str, dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    warn_fleet_dir_virtualization_on_write(
        path.parent, context="writing capacity_starvation_state.json"
    )
    payload = {"version": 1, "generated_at": utc_now(), "repos": repos}
    write_json_atomic(path, payload)


def _iso_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def detect_capacity_starvation_escalation(
    plan: Any,
    *,
    fleet_dir_override: str | None,
    fleet_state_path: Path,
    escalation_config: RunnerCapacityEscalationConfig,
    dry_run: bool,
    now: datetime.datetime | None = None,
) -> list[dict[str, Any]]:
    if dry_run or not escalation_config.enabled:
        return []
    starved = _starved_repos_from_plan(plan)

    resolved_now = now if now is not None else datetime.datetime.now(datetime.UTC)
    state_path = layout.capacity_starvation_state_path(override=fleet_dir_override)
    prior = _load_capacity_starvation_state(state_path)

    threshold = datetime.timedelta(minutes=escalation_config.starvation_escalation_minutes)
    next_state: dict[str, dict[str, Any]] = {}
    events: list[dict[str, Any]] = []

    for s in starved:
        repo = s["repo"]
        entry = prior.get(repo)
        if entry is None:
            next_state[repo] = {"starved_since": _iso_utc(resolved_now), "escalated": False}
            continue
        starved_since_iso = entry["starved_since"]
        next_state[repo] = {
            "starved_since": starved_since_iso,
            "escalated": entry["escalated"],
        }
        if entry["escalated"]:
            continue
        try:
            starved_since = datetime.datetime.fromisoformat(starved_since_iso)
        except ValueError:
            next_state[repo] = {"starved_since": _iso_utc(resolved_now), "escalated": False}
            continue
        if starved_since.tzinfo is None:
            starved_since = starved_since.replace(tzinfo=datetime.UTC)
        if resolved_now - starved_since >= threshold:
            duration_seconds = int((resolved_now - starved_since).total_seconds())
            payload = {
                "repo": repo,
                "demand": s["demand"],
                "capacity": s["capacity"],
                "running": s["running"],
                "spare_budget": s["spare_budget"],
                "starved_since": starved_since_iso,
                "duration_seconds": duration_seconds,
                "escalation_minutes": escalation_config.starvation_escalation_minutes,
                "remedy": (
                    "provision more runners for this repo (runner_scaling or "
                    "config.cmd); runner_allocation cannot mint registrations"
                ),
            }
            log_event(
                fleet_state_path,
                CAPACITY_STARVATION_ESCALATION_KIND,
                payload,
                repo=repo,
                level="error",
            )
            events.append(
                {
                    "repo_key": "fleet",
                    "type": CAPACITY_STARVATION_ESCALATION_KIND,
                    "repo": repo,
                    "demand": s["demand"],
                    "capacity": s["capacity"],
                    "running": s["running"],
                    "spare_budget": s["spare_budget"],
                    "starved_since": starved_since_iso,
                    "duration_seconds": duration_seconds,
                    "reason": (
                        f"{repo}: CI demand {s['demand']} exceeds its "
                        f"{s['capacity']} registered runner(s) for "
                        f"{duration_seconds // 60} min while "
                        f"{s['spare_budget']} budget slot(s) sit idle -- "
                        "provision more runners; allocation cannot"
                    ),
                }
            )
            next_state[repo]["escalated"] = True

    _save_capacity_starvation_state(state_path, next_state)
    return events


def build_capacity_starvation_attention_entry(event: dict[str, Any]) -> AttentionEntry:
    return AttentionEntry(
        issue_number=-1,
        adapter_kind=event.get("repo") or event.get("repo_key", "fleet"),
        health="ERROR",
        previous_health=None,
        last_log_line=event.get("reason"),
        pid=None,
    )
