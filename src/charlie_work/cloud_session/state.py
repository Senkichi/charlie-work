"""Per-issue record of the cloud session a watcher started.

It outlives the watcher process, so the next launch for the same issue can
tell an earlier, possibly still running, session to stop before it starts a
new one on the same branch.

The file has several writers in separate processes: the watcher, the release
process the fleet starts when it reaps a watcher, and the next attempt's
watcher. Every write goes through ``advisory_file_lock`` on the record, and
the lock is held only around reading and writing it, never across a network
call, so a writer waits at most for another writer's file operations.
"""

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
    """The saved state, or None when there is none or it cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return CloudSessionState(**data)
    except (OSError, ValueError, TypeError):
        return None


def save(path: Path, state: CloudSessionState) -> None:
    """Write ``state``, serialised with every other writer of the record.

    Raises ``OSError`` when it cannot be written and ``StateLockBusy`` when
    another writer holds the record's lock past the lock budget.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with advisory_file_lock(path):
        write_json_atomic(path, asdict(state))


def save_finished(path: Path, recorded: CloudSessionState) -> CloudSessionState | None:
    """Record ``recorded``'s session as finished, unless the file has moved on.

    Under the record's lock, the file is read again and written only while it
    still holds ``recorded``'s attempt and session, unfinished: a newer
    attempt's record, or one already finished, is never overwritten. Returns
    what the file holds afterwards: the finished record when it was written,
    the record found otherwise, or None when the file holds none. Raises as
    ``save`` does.
    """
    with advisory_file_lock(path):
        current = load(path)
        if current is None or current.finished or not current.is_same_session(recorded):
            return current
        finished = recorded.finish()
        write_json_atomic(path, asdict(finished))
        return finished
