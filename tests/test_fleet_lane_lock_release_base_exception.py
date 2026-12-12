"""A BaseException while building a Fleet pass Lane still releases the repo lock.

``fleet_loop`` takes the per-repo supervisor lock, then builds the GitHub
client and the ``OrchestratorApp`` and submits the Lane body. That block
released the lock only on ``Exception``, so a ``BaseException`` (a
``PassDeadlineExceeded`` refusal, a ``KeyboardInterrupt``) raised during
construction left the lock held by an orphaned handle for as long as the
exception's traceback lived. The fix releases on ``BaseException`` and
re-raises, so the exception still leaves ``fleet_loop`` exactly as before.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
)
from _local_lane_fixtures import _init_repo
from charlie_work import layout
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.pass_deadline import PassDeadlineExceeded
from charlie_work.supervise import try_acquire_supervisor_lock
from charlie_work.workflow import OrchestratorApp


class _Interrupt(BaseException):
    """Stands in for KeyboardInterrupt without interrupting pytest."""


def _fleet_with_one_repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "docs" / "issues").mkdir(parents=True)
    config_path = repo / "orchestrator.config.yaml"
    config_path.write_text(
        yaml.safe_dump({"local_issues": {"enabled": True, "issues_dir": "docs/issues"}}),
        encoding="utf-8",
    )
    state_dir = repo / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    entry = {
        "repo_root": str(repo),
        "name_with_owner": "owner/repo",
        "config_path": str(config_path),
        "state_dir": str(state_dir),
        "last_seen": "2026-01-01T00:00:00Z",
    }
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": {"owner/repo": entry}}), encoding="utf-8"
    )
    return fleet_dir, state_dir


@pytest.mark.parametrize(
    "exc_type", [_Interrupt, PassDeadlineExceeded], ids=["interrupt", "deadline"]
)
def test_lock_is_released_when_app_construction_raises_a_base_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc_type: type[BaseException]
) -> None:
    fleet_dir, state_dir = _fleet_with_one_repo(tmp_path)
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))

    def _raise(self: OrchestratorApp, *_args: object, **_kwargs: object) -> None:
        raise exc_type("app construction interrupted")

    monkeypatch.setattr(OrchestratorApp, "__init__", _raise)

    with pytest.raises(exc_type) as excinfo:
        fleet_loop(fleet_dir_override=str(fleet_dir), global_config=None, work_only=True)

    # ``excinfo`` keeps the traceback, and with it fleet_loop's frame, alive
    # here, so a lock that was never released is still held at this point.
    assert excinfo.value is not None
    lock = try_acquire_supervisor_lock(layout.supervisor_lock_path(state_dir))
    assert lock is not None, "the per-repo supervisor lock must be free again"
    lock.release()
