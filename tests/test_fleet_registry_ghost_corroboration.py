from __future__ import annotations

import json
import os
from pathlib import Path


def test_count_fleet_live_sessions_corroborates_ghost_worker(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from charlie_work import layout
    from charlie_work.fleet_registry import count_fleet_live_sessions

    fleet_dir = tmp_path / ".fleet"
    fleet_dir.mkdir(parents=True)

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    state_dir = repo / ".var" / "charlie-work"
    sessions_dir = layout.sessions_dir_default(state_dir)
    sessions_dir.mkdir(parents=True)

    (state_dir / "state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "issues": {
                    "7": {
                        "status": "dispatched",
                        "worker_pid": os.getpid(),
                        "worker_process_start_time": None,
                    }
                },
                "prs": {},
                "events": [],
            }
        ),
        encoding="utf-8",
    )
    (fleet_dir / "fleet.json").write_text(
        json.dumps(
            {
                "version": 1,
                "repos": {
                    "owner/repo": {
                        "repo_root": str(repo),
                        "name_with_owner": "owner/repo",
                        "config_path": str(repo / "orchestrator.config.yaml"),
                        "state_dir": str(state_dir),
                        "first_seen": "2024-01-01T00:00:00Z",
                        "last_seen": "2024-01-01T00:00:00Z",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    live_count, skipped_repos = count_fleet_live_sessions(None)

    assert live_count == 1
    assert skipped_repos == []
