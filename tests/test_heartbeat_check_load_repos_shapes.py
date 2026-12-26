"""``heartbeat_check.load_repos`` reports a malformed fleet.json entry, never crashes.

Issues 3344 and 3348 taught ``load_repos`` to report a non-mapping ``repos``
and to skip an entry with no recorded ``repo_root``, but an entry that is not
an object, a ``repo_root`` that is present but not a string, and a
``state_dir`` that is present but null, blank or not a string still raised
out of the heartbeat (``AttributeError`` or ``TypeError``) or read the
process cwd. And a relative ``config_path`` was read against the cwd, while
every ``charlie_work`` registry reader anchors it at ``repo_root``
(``repo_retirement.entry_config_path``, issue 3350).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from _heartbeat_check_fixtures import _load_heartbeat_check


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


def _write_fleet(fleet_dir: Path, repos: dict[str, Any]) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    root = tmp_path / "live"
    root.mkdir()
    good = {"repo_root": str(root), "state_dir": str(tmp_path / "state")}
    return {"fleet_dir": fleet_dir, "root": root, "elsewhere": elsewhere, "good": good}


@pytest.mark.parametrize("entry", ["x", ["a"], 7, None], ids=["str", "list", "int", "null"])
def test_non_object_entry_is_a_fleet_registry_anomaly(
    hb: ModuleType, setup: dict[str, Any], entry: object
) -> None:
    _write_fleet(setup["fleet_dir"], {"owner/live": setup["good"], "owner/bad": entry})

    repos, error = hb.load_repos()

    assert repos == []
    assert error is not None
    assert "owner/bad" in error
    assert type(entry).__name__ in error


@pytest.mark.parametrize("root", [123, ["C:/x"], True], ids=["int", "list", "bool"])
def test_present_non_string_repo_root_is_a_fleet_registry_anomaly(
    hb: ModuleType, setup: dict[str, Any], root: object
) -> None:
    bad = {"repo_root": root, "state_dir": str(setup["root"] / "state")}
    _write_fleet(setup["fleet_dir"], {"owner/live": setup["good"], "owner/bad": bad})

    repos, error = hb.load_repos()

    assert repos == []
    assert error is not None
    assert "owner/bad" in error
    assert type(root).__name__ in error


@pytest.mark.parametrize("state_dir", [None, "", 5], ids=["null", "blank", "int"])
def test_unusable_state_dir_is_a_fleet_registry_anomaly(
    hb: ModuleType, setup: dict[str, Any], state_dir: object
) -> None:
    bad = {"repo_root": str(setup["root"]), "state_dir": state_dir}
    _write_fleet(setup["fleet_dir"], {"owner/live": setup["good"], "owner/bad": bad})

    repos, error = hb.load_repos()

    assert repos == []
    assert error is not None
    assert "owner/bad" in error
    assert "state_dir" in error


def test_absent_state_dir_is_still_skipped_silently(hb: ModuleType, setup: dict[str, Any]) -> None:
    bad = {"repo_root": str(setup["root"])}
    _write_fleet(setup["fleet_dir"], {"owner/live": setup["good"], "owner/bad": bad})

    repos, error = hb.load_repos()

    assert error is None
    assert [repo.slug for repo in repos] == ["owner/live"]


@pytest.mark.parametrize("root", ["__absent__", None, ""], ids=["absent", "null", "blank"])
def test_rootless_entry_is_still_skipped_silently(
    hb: ModuleType, setup: dict[str, Any], root: object
) -> None:
    bad: dict[str, Any] = {"state_dir": str(setup["root"] / "state")}
    if root != "__absent__":
        bad["repo_root"] = root
    _write_fleet(setup["fleet_dir"], {"owner/live": setup["good"], "owner/bad": bad})

    repos, error = hb.load_repos()

    assert error is None
    assert [repo.slug for repo in repos] == ["owner/live"]


def test_relative_config_path_is_anchored_at_repo_root(
    hb: ModuleType, setup: dict[str, Any]
) -> None:
    root: Path = setup["root"]
    (root / "conf").mkdir()
    (root / "conf" / "orch.yaml").write_text("local_issues:\n  enabled: true\n", encoding="utf-8")
    # The same relative path under the cwd says the opposite; it must not be read.
    (setup["elsewhere"] / "conf").mkdir()
    (setup["elsewhere"] / "conf" / "orch.yaml").write_text(
        "local_issues:\n  enabled: false\n", encoding="utf-8"
    )
    entry = dict(setup["good"], config_path="conf/orch.yaml")
    _write_fleet(setup["fleet_dir"], {"owner/live": entry})

    repos, error = hb.load_repos()

    assert error is None
    assert repos[0].config_path == root / "conf" / "orch.yaml"
    assert repos[0].local_issues_enabled is True


def test_absolute_config_path_passes_through(hb: ModuleType, setup: dict[str, Any]) -> None:
    config_path = setup["root"] / "orchestrator.config.yaml"
    config_path.write_text("local_issues:\n  enabled: true\n", encoding="utf-8")
    entry = dict(setup["good"], config_path=str(config_path))
    _write_fleet(setup["fleet_dir"], {"owner/live": entry})

    repos, error = hb.load_repos()

    assert error is None
    assert repos[0].config_path == config_path


@pytest.mark.parametrize("config_path", ["__absent__", ""], ids=["absent", "blank"])
def test_unrecorded_config_path_reads_the_default_file_under_repo_root(
    hb: ModuleType, setup: dict[str, Any], config_path: str
) -> None:
    root: Path = setup["root"]
    (root / "orchestrator.config.yaml").write_text(
        "local_issues:\n  enabled: true\n", encoding="utf-8"
    )
    entry = dict(setup["good"])
    if config_path != "__absent__":
        entry["config_path"] = config_path
    _write_fleet(setup["fleet_dir"], {"owner/live": entry})

    repos, error = hb.load_repos()

    assert error is None
    assert repos[0].config_path == root / "orchestrator.config.yaml"
    assert repos[0].local_issues_enabled is True
