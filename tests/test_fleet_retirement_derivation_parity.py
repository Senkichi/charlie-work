"""Parity table for every derivation of a registered repo's retirement.

The derivations are deliberately separate: the raw-YAML readers preserve a
recorded flag when the repo's own file gives no usable answer, the typed
config loader either validates the value or raises, the live-count walker
inherits that loaded answer, and the heartbeat reimplements the raw
``entry_is_retired`` rule because scripts cannot import ``charlie_work``.
This module pins the answer each one gives over one fixture table so a later
edit that makes one drift fails here.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Literal

import pytest

from _heartbeat_check_fixtures import _load_heartbeat_check
from charlie_work.fleet_registry import _iter_registered_repo_contexts
from charlie_work.global_config import load_layered_config
from charlie_work.repo_retirement import (
    config_is_retired,
    entry_config_path,
    entry_is_retired,
    touched_retired_flag,
)

REPO_KEY = "owner/repo"
CONFIG_NAME = "repo.config.yaml"
RAISES = "raises"

Shape = Literal["relative", "absolute"]


@dataclass(frozen=True)
class RetirementRow:
    row_id: str
    config_text: str | None
    entry_recorded_false: bool
    entry_recorded_true: bool
    loaded: bool | str
    walker: str
    heartbeat_recorded_false: bool
    heartbeat_recorded_true: bool

    def entry_expected(self, recorded: bool) -> bool:
        return self.entry_recorded_true if recorded else self.entry_recorded_false

    def heartbeat_expected(self, recorded: bool) -> bool:
        return self.heartbeat_recorded_true if recorded else self.heartbeat_recorded_false


ROWS = (
    RetirementRow(
        row_id="retired_true",
        config_text="fleet:\n  retired: true\n",
        entry_recorded_false=True,
        entry_recorded_true=True,
        loaded=True,
        walker="excluded",
        heartbeat_recorded_false=True,
        heartbeat_recorded_true=True,
    ),
    RetirementRow(
        row_id="retired_false",
        config_text="fleet:\n  retired: false\n",
        entry_recorded_false=False,
        entry_recorded_true=False,
        loaded=False,
        walker="yielded",
        heartbeat_recorded_false=False,
        heartbeat_recorded_true=False,
    ),
    RetirementRow(
        row_id="retired_absent",
        config_text="fleet: {}\n",
        entry_recorded_false=False,
        entry_recorded_true=False,
        loaded=False,
        walker="yielded",
        heartbeat_recorded_false=False,
        heartbeat_recorded_true=False,
    ),
    RetirementRow(
        row_id="no_fleet_section",
        config_text="dispatch: {}\n",
        entry_recorded_false=False,
        entry_recorded_true=False,
        loaded=False,
        walker="yielded",
        heartbeat_recorded_false=False,
        heartbeat_recorded_true=False,
    ),
    RetirementRow(
        row_id="empty_file",
        config_text="",
        entry_recorded_false=False,
        entry_recorded_true=False,
        loaded=False,
        walker="yielded",
        heartbeat_recorded_false=False,
        heartbeat_recorded_true=False,
    ),
    # Kept difference: the raw derivation coerces the scalar with bool(...);
    # the typed config rejects it, so the load gives no answer and the walker
    # skips the repo.
    RetirementRow(
        row_id="retired_string",
        config_text="fleet:\n  retired: 'yes'\n",
        entry_recorded_false=True,
        entry_recorded_true=True,
        loaded=RAISES,
        walker="skipped",
        heartbeat_recorded_false=True,
        heartbeat_recorded_true=True,
    ),
    # Kept difference: the raw derivation coerces the scalar with bool(...);
    # the typed config rejects it, so the load gives no answer and the walker
    # skips the repo.
    RetirementRow(
        row_id="retired_one",
        config_text="fleet:\n  retired: 1\n",
        entry_recorded_false=True,
        entry_recorded_true=True,
        loaded=RAISES,
        walker="skipped",
        heartbeat_recorded_false=True,
        heartbeat_recorded_true=True,
    ),
    # Kept difference with the recorded flag on: the raw derivation preserves
    # that flag when the fleet section is not a mapping; the loaded config
    # reads defaults instead, so the walker counts the repo.
    RetirementRow(
        row_id="fleet_not_mapping",
        config_text="fleet:\n  - 1\n",
        entry_recorded_false=False,
        entry_recorded_true=True,
        loaded=False,
        walker="yielded",
        heartbeat_recorded_false=False,
        heartbeat_recorded_true=True,
    ),
    # Kept difference with the recorded flag on: the raw derivation preserves
    # that flag when the document is not a mapping; the loaded config reads
    # defaults instead, so the walker counts the repo.
    RetirementRow(
        row_id="top_level_list",
        config_text="- a\n",
        entry_recorded_false=False,
        entry_recorded_true=True,
        loaded=False,
        walker="yielded",
        heartbeat_recorded_false=False,
        heartbeat_recorded_true=True,
    ),
    # Kept difference: the raw derivation preserves the recorded flag when
    # the YAML cannot parse; the typed load raises, so it gives no answer and
    # the walker skips the repo.
    RetirementRow(
        row_id="invalid_yaml",
        config_text="fleet: [unclosed\n",
        entry_recorded_false=False,
        entry_recorded_true=True,
        loaded=RAISES,
        walker="skipped",
        heartbeat_recorded_false=False,
        heartbeat_recorded_true=True,
    ),
    # Kept difference with the recorded flag on: the raw derivation preserves
    # that flag when no readable file exists; the loaded config reads defaults
    # instead, so the walker counts the repo.
    RetirementRow(
        row_id="missing_file",
        config_text=None,
        entry_recorded_false=False,
        entry_recorded_true=True,
        loaded=False,
        walker="yielded",
        heartbeat_recorded_false=False,
        heartbeat_recorded_true=True,
    ),
)


def _case_id(row: RetirementRow, recorded: bool, shape: Shape | None = None) -> str:
    case_id = f"{row.row_id}-recorded_{str(recorded).lower()}"
    if shape is not None:
        case_id = f"{case_id}-{shape}"
    return case_id


def _in_package_cases() -> list[pytest.ParameterSet]:
    return [
        pytest.param(row, recorded, shape, id=_case_id(row, recorded, shape))
        for row in ROWS
        for recorded in (False, True)
        for shape in ("relative", "absolute")
    ]


def _heartbeat_cases() -> list[pytest.ParameterSet]:
    return [
        pytest.param(row, recorded, id=_case_id(row, recorded))
        for row in ROWS
        for recorded in (False, True)
    ]


def _build_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    row: RetirementRow,
    *,
    recorded: bool,
    shape: Shape,
) -> tuple[Path, Path, dict[str, object]]:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    state_dir = repo / ".var" / "charlie-work"
    state_dir.mkdir(parents=True)

    config_path = repo / CONFIG_NAME
    if row.config_text is not None:
        config_path.write_text(row.config_text, encoding="utf-8")

    entry: dict[str, object] = {
        "repo_root": str(repo),
        "config_path": CONFIG_NAME if shape == "relative" else str(config_path),
        "state_dir": str(state_dir),
        "retired": recorded,
        "last_seen": "2026-01-01T00:00:00Z",
    }
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": {REPO_KEY: entry}}), encoding="utf-8"
    )

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    monkeypatch.chdir(elsewhere)
    return repo, fleet_dir, entry


def _loaded_reading(repo: Path, fleet_dir: Path, entry: dict[str, object]) -> bool | str:
    try:
        config = load_layered_config(
            repo,
            entry_config_path(repo, entry),
            fleet_dir_override=str(fleet_dir),
        )
    except Exception:
        return RAISES
    return config_is_retired(config)


def _walker_reading(fleet_dir: Path) -> str:
    skipped: list[str] = []
    yielded = [key for key, *_ in _iter_registered_repo_contexts(str(fleet_dir), skipped)]
    if REPO_KEY in yielded:
        return "yielded"
    if REPO_KEY in skipped:
        return "skipped"
    return "excluded"


@pytest.mark.parametrize(("row", "recorded", "shape"), _in_package_cases())
def test_in_package_retirement_derivations(
    row: RetirementRow,
    recorded: bool,
    shape: Shape,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, fleet_dir, entry = _build_case(
        tmp_path, monkeypatch, row, recorded=recorded, shape=shape
    )

    entry_reading = entry_is_retired(entry)
    touched_reading = touched_retired_flag(entry)
    loaded_reading = _loaded_reading(repo, fleet_dir, entry)
    walker_reading = _walker_reading(fleet_dir)

    assert entry_reading is row.entry_expected(recorded)
    assert touched_reading == entry_reading
    assert loaded_reading == row.loaded
    assert walker_reading == row.walker


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


@pytest.mark.parametrize(("row", "recorded"), _heartbeat_cases())
def test_heartbeat_load_repos_retired_against_entry_is_retired(
    row: RetirementRow,
    recorded: bool,
    hb: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Absolute shape only: config_path anchoring has its own shape tests, and
    # this parity table needs only one shape per row.
    _repo, _fleet_dir, entry = _build_case(
        tmp_path, monkeypatch, row, recorded=recorded, shape="absolute"
    )

    repos, error = hb.load_repos()
    assert error is None
    assert len(repos) == 1
    heartbeat_reading = repos[0].retired
    entry_reading = entry_is_retired(entry)

    assert heartbeat_reading == entry_reading
    assert heartbeat_reading is row.heartbeat_expected(recorded)
