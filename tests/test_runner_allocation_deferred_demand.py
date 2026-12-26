from __future__ import annotations

import importlib
import logging
from pathlib import Path

import pytest
import yaml
from charlie_work.config import ConfigError, OrchestratorConfig, build_config_from_data
from charlie_work.config_validation import ConstructionError
from charlie_work.global_config import load_layered_config
from charlie_work.instrumentation import _LEVEL_BY_KIND
from ci_fleet.config import DeferredDemand

_VALID_ENTRY = {"labels": ["cap-py"], "after_seconds": 180}
_BAD_AFTER_SECONDS = [0, -5, "180", 1.5]
_REPO_YAML = "dispatch:\n  default_limit: 2\n"


def _deferred(entries: object) -> object:
    data = {"runner_allocation": {"deferred_demand": entries}}
    return build_config_from_data(data).runner_allocation.deferred_demand


def _load_layered(tmp_path: Path, entry: dict[str, object]) -> OrchestratorConfig:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    global_yaml = yaml.safe_dump({"runner_allocation": {"deferred_demand": [entry]}})
    (fleet / "config.yaml").write_text(global_yaml, encoding="utf-8")
    (repo / "orchestrator.config.yaml").write_text(_REPO_YAML, encoding="utf-8")
    return load_layered_config(repo, None, fleet_dir_override=str(fleet))


def test_default_is_empty() -> None:
    assert OrchestratorConfig().runner_allocation.deferred_demand == ()


def test_entries_parse_with_lowercased_labels() -> None:
    parsed = _deferred([{"labels": ["Self-Hosted", "cap-py"], "after_seconds": 180}])
    assert parsed == (
        DeferredDemand(labels=frozenset({"self-hosted", "cap-py"}), after_seconds=180),
    )


def test_empty_list_is_the_kill_switch() -> None:
    assert _deferred([]) == ()


@pytest.mark.parametrize("bad", _BAD_AFTER_SECONDS)
def test_after_seconds_must_be_a_positive_int(bad: object) -> None:
    with pytest.raises(
        ConfigError, match=r"runner_allocation\.deferred_demand\[0\]\.after_seconds"
    ):
        _deferred([{"labels": ["cap-py"], "after_seconds": bad}])


def test_unknown_entry_key_is_rejected() -> None:
    with pytest.raises(ConfigError, match=r"deferred_demand"):
        _deferred([{"labels": ["cap-py"], "after_seconds": 180, "age": 1}])


def test_valid_deferred_demand_in_the_global_layer_survives_the_layered_load(
    tmp_path: Path,
) -> None:
    config = _load_layered(tmp_path, _VALID_ENTRY)
    assert [Path(s).name for s in config.sources] == ["config.yaml", "orchestrator.config.yaml"]
    assert config.runner_allocation.deferred_demand == (
        DeferredDemand(labels=frozenset({"cap-py"}), after_seconds=180),
    )


@pytest.mark.parametrize("bad", _BAD_AFTER_SECONDS)
def test_bad_after_seconds_in_the_global_layer_is_rescued_onto_the_repo_layer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, bad: object
) -> None:
    with caplog.at_level(logging.WARNING, logger="charlie_work.global_config"):
        config = _load_layered(tmp_path, {**_VALID_ENTRY, "after_seconds": bad})

    assert [Path(s).name for s in config.sources] == ["orchestrator.config.yaml"]
    assert config.dispatch.default_limit == 2
    assert config.runner_allocation.deferred_demand == ()
    warnings = [
        r.getMessage() for r in caplog.records if "global layer was discarded" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "runner_allocation.deferred_demand[0].after_seconds" in warnings[0]


@pytest.mark.parametrize(
    "bad",
    [[], "cap-py", [1]],
    ids=["empty", "bare-string", "non-string-label"],
)
def test_bad_labels_in_the_global_layer_stays_loud(tmp_path: Path, bad: object) -> None:
    with pytest.raises(ConstructionError, match=r"runner_allocation\.deferred_demand\[0\]"):
        _load_layered(tmp_path, {**_VALID_ENTRY, "labels": bad})


def test_installed_ci_fleet_ships_the_deferred_demand_spill_module() -> None:
    importlib.import_module("ci_fleet.spill")


@pytest.mark.parametrize("kind", ["deferred_demand_spilled", "platform_feature_skipped"])
def test_ci_fleet_event_kinds_are_registered_as_info(kind: str) -> None:
    assert _LEVEL_BY_KIND.get(kind) == "info"
