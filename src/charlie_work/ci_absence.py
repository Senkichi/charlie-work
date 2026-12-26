from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CiAbsence:
    kind: str
    head_sha: str


def runs_terminally_without_jobs(runs: list[dict[str, Any]]) -> bool:
    if not runs:
        return False
    for run in runs:
        if not isinstance(run, dict) or run.get("status") != "completed":
            return False
        jobs = run.get("jobs")
        if isinstance(jobs, list):
            if jobs:
                return False
        elif run.get("conclusion") not in ("failure", "startup_failure"):
            return False
    return True
