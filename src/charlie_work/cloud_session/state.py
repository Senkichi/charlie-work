"""Per-issue record of the cloud session a watcher started.

It outlives the watcher process, so the next launch for the same issue can
tell an earlier, possibly still running, session to stop before it starts a
new one on the same branch.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ..atomic_write import write_json_atomic


@dataclass(frozen=True)
class CloudSessionState:
    attempt: int
    session_id: str
    url: str
    prompt_branch: str
    outcome_branch: str
    started_at: str
    finished: bool = False

    def finish(self) -> CloudSessionState:
        return replace(self, finished=True)


def state_path(sessions_dir: Path, issue_number: int) -> Path:
    return sessions_dir / f"issue-{issue_number}.cloud-state.json"


def load(path: Path) -> CloudSessionState | None:
    """The saved state, or None when there is none or it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return CloudSessionState(**data)
    except (OSError, ValueError, TypeError):
        return None


def save(path: Path, state: CloudSessionState) -> None:
    write_json_atomic(path, asdict(state))
