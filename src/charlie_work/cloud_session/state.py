from __future__ import annotations

import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ..atomic_write import write_json_atomic
from ..state import advisory_file_lock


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

    def is_same_session(self, other: CloudSessionState) -> bool:
        return (self.attempt, self.session_id) == (other.attempt, other.session_id)


def state_path(sessions_dir: Path, issue_number: int) -> Path:
    return sessions_dir / f"issue-{issue_number}.cloud-state.json"


def load(path: Path) -> CloudSessionState | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return CloudSessionState(**data)
    except (OSError, ValueError, TypeError):
        return None


def save(path: Path, state: CloudSessionState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with advisory_file_lock(path):
        write_json_atomic(path, asdict(state))


def save_finished(path: Path, recorded: CloudSessionState) -> CloudSessionState | None:
    with advisory_file_lock(path):
        current = load(path)
        if current is None or current.finished or not current.is_same_session(recorded):
            return current
        finished = recorded.finish()
        write_json_atomic(path, asdict(finished))
        return finished
