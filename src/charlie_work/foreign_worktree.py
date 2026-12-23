from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

from .atomic_write import write_json_atomic
from .config import WRITER_MARKER_FILENAME
from .safe_path import contains


OPERATOR_MARKER_SESSION_ID = "operator-claim"
OPERATOR_MARKER_KIND = "operator"


def _write_json_atomic(path: Path, value: Any) -> None:
    write_json_atomic(path, value)


def write_worktree_marker(
    worktree_path: Path,
    pid: int,
    session_id: str,
    kind: str = "worker",
    *,
    process_start_time: float | None = None,
) -> None:
    marker_path = worktree_path / WRITER_MARKER_FILENAME
    marker: dict[str, Any] = {
        "pid": pid,
        "session_id": session_id,
        "started_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "kind": kind,
    }
    if process_start_time is not None:
        marker["process_start_time"] = process_start_time
    _write_json_atomic(marker_path, marker)


def read_worktree_marker(worktree_path: Path) -> dict[str, Any] | None:
    marker_path = worktree_path / WRITER_MARKER_FILENAME
    if not marker_path.exists():
        return None
    try:
        with marker_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def remove_worktree_marker(worktree_path: Path, session_id: str | None = None) -> bool:
    marker_path = worktree_path / WRITER_MARKER_FILENAME
    if not marker_path.exists():
        return False
    if session_id is not None:
        marker = read_worktree_marker(worktree_path)
        if marker is None or marker.get("session_id") != session_id:
            return False
    try:
        marker_path.unlink()
        return True
    except OSError:
        return False


class WorktreeForeignWriterError(RuntimeError):
    def __init__(
        self,
        *,
        worktree_path: Path,
        pid: int | None,
        session_id: str | None,
        detail: str | None = None,
    ) -> None:
        self.worktree_path = worktree_path
        self.pid = pid
        self.session_id = session_id
        if pid is None and session_id is None:
            message = (
                f"worktree {worktree_path} is a foreign checkout the "
                f"orchestrator did not create; refusing to adopt it"
            )
            if detail:
                message = f"{message} ({detail})"
            super().__init__(message)
        else:
            super().__init__(
                f"worktree {worktree_path} has a live foreign writer "
                f"(pid={pid}, session_id={session_id})"
            )


def find_branch_worktree(existing_worktrees: list[dict], branch: str) -> dict | None:
    return next(
        (
            wt
            for wt in existing_worktrees
            if wt.get("branch", "").removeprefix("refs/heads/") == branch
        ),
        None,
    )


def check_foreign_adoption(
    foreign_path: Path,
    *,
    managed_path: Path,
    repo_root: Path,
    registered: list[dict],
    recovery: bool,
    marker_guard: Callable[[Path], None] | None = None,
    operator_worktree_roots: tuple[str, ...] = (),
) -> bool:
    def _refuse(detail: str) -> NoReturn:
        raise WorktreeForeignWriterError(
            worktree_path=foreign_path, pid=None, session_id=None, detail=detail
        )

    resolved_path = foreign_path.resolve()
    main_paths = {repo_root.resolve()}
    if registered:
        main_paths.add(Path(registered[0]["worktree"]).resolve())
    if resolved_path in main_paths:
        _refuse("the branch is checked out in the repo's main checkout")
    if resolved_path == managed_path.resolve():
        return False
    if not foreign_path.is_dir():
        _refuse("the registered worktree directory is missing (prunable)")
    for root in operator_worktree_roots:
        if contains(repo_root / root, foreign_path):
            _refuse("operator session worktree")
    marker = read_worktree_marker(foreign_path)
    if recovery:
        is_worker_marker = (
            marker is not None
            and marker.get("kind", "worker") == "worker"
            and isinstance(marker.get("session_id"), str)
            and not marker["session_id"].startswith("operator-")
            and isinstance(marker.get("pid"), int)
            and marker["pid"] > 0
        )
        if not is_worker_marker:
            _refuse("recovery cannot prove prior orchestrator ownership (no worker writer marker)")
    if marker_guard is not None:
        marker_guard(foreign_path)
        if recovery and marker is not None and read_worktree_marker(foreign_path) is None:
            _write_json_atomic(foreign_path / WRITER_MARKER_FILENAME, marker)
    return True


def log_foreign_adopted(
    state_file: Path,
    *,
    issue_number: int | None,
    worktree_path: Path,
    branch: str,
    recovery: bool,
) -> None:
    try:
        from .instrumentation import log_event

        log_event(
            state_file,
            "worktree_foreign_adopted",
            {
                "issue_number": issue_number,
                "worktree_path": str(worktree_path),
                "branch": branch,
                "recovery": recovery,
            },
        )
    except Exception:  # noqa: BLE001 — instrumentation is best-effort
        pass
