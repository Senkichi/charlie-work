from __future__ import annotations

from datetime import datetime
from typing import Any

from . import host as _host


def _worktree_reclamation(data: dict[str, Any]) -> dict[str, Any]:
    sched = data.get("worktree_reclamation")
    if not isinstance(sched, dict):
        return {}
    return dict(sched)


def is_worktree_reclamation_due(data: dict[str, Any]) -> bool:
    next_at = _worktree_reclamation(data).get("next_run_at")
    if not next_at:
        return True
    try:
        next_time = datetime.fromisoformat(next_at.replace("Z", "+00:00"))
        return _host.current().clock.now() >= next_time
    except (ValueError, TypeError):
        return True


def schedule_worktree_reclamation(data: dict[str, Any], next_run_at: str) -> dict[str, Any]:
    sched = _worktree_reclamation(data)
    sched["next_run_at"] = next_run_at
    return {**data, "worktree_reclamation": sched}


def _reconcile_pass(data: dict[str, Any]) -> dict[str, Any]:
    section = data.get("reconcile_pass")
    if not isinstance(section, dict):
        return {}
    return dict(section)


def is_reconcile_due(data: dict[str, Any]) -> bool:
    next_at = _reconcile_pass(data).get("next_reconcile_at")
    if not next_at:
        return True
    try:
        next_time = datetime.fromisoformat(next_at.replace("Z", "+00:00"))
        return _host.current().clock.now() >= next_time
    except (ValueError, TypeError):
        return True


def arm_reconcile_pass(data: dict[str, Any], next_reconcile_at: str) -> dict[str, Any]:
    section = _reconcile_pass(data)
    section["next_reconcile_at"] = next_reconcile_at
    return {**data, "reconcile_pass": section}


def _deescalation_pass(data: dict[str, Any]) -> dict[str, Any]:
    section = data.get("deescalation_pass")
    if not isinstance(section, dict):
        return {}
    return dict(section)


def is_deescalation_due(data: dict[str, Any]) -> bool:
    next_at = _deescalation_pass(data).get("next_deescalation_at")
    if not next_at:
        return True
    try:
        next_time = datetime.fromisoformat(next_at.replace("Z", "+00:00"))
        return _host.current().clock.now() >= next_time
    except (ValueError, TypeError):
        return True


def arm_deescalation_pass(data: dict[str, Any], next_deescalation_at: str) -> dict[str, Any]:
    section = _deescalation_pass(data)
    section["next_deescalation_at"] = next_deescalation_at
    return {**data, "deescalation_pass": section}
