from __future__ import annotations

import pathlib
from dataclasses import replace

import pytest

from charlie_work.config import ConfigError, OrchestratorConfig, load_config
from charlie_work.global_config import load_layered_config


def _repo_with_config(root: pathlib.Path, text: str) -> pathlib.Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "orchestrator.config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_no_path_records_no_sources() -> None:
    assert load_config().sources == ()


def test_absent_file_records_no_sources(tmp_path: pathlib.Path) -> None:
    assert load_config(tmp_path / "nope.yaml").sources == ()


def test_read_file_is_recorded(tmp_path: pathlib.Path) -> None:
    path = _repo_with_config(tmp_path, "dispatch:\n  default_limit: 7\n")
    config = load_config(path)
    assert config.dispatch.default_limit == 7
    assert config.sources == (str(path),)


def test_configured_off_is_distinguishable_from_never_loaded(
    tmp_path: pathlib.Path,
) -> None:
    defaults = OrchestratorConfig()
    literal = "true" if defaults.review_dispatch.enabled else "false"
    path = _repo_with_config(tmp_path, f"review_dispatch:\n  enabled: {literal}\n")

    loaded = load_config(path)

    assert loaded == defaults
    assert loaded.review_dispatch.enabled == defaults.review_dispatch.enabled
    assert loaded.sources == (str(path),)
    assert defaults.sources == ()


def test_empty_file_still_records_a_source(tmp_path: pathlib.Path) -> None:
    path = _repo_with_config(tmp_path, "")
    config = load_config(path)
    assert config == OrchestratorConfig()
    assert config.sources == (str(path),)


def test_sources_cannot_be_declared_by_a_config_file(tmp_path: pathlib.Path) -> None:
    path = _repo_with_config(tmp_path, "sources:\n  - /somewhere/else.yaml\n")
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    assert "sources" in str(excinfo.value)


def test_provenance_is_excluded_from_the_valid_section_list(
    tmp_path: pathlib.Path,
) -> None:
    path = _repo_with_config(tmp_path, "bogus_section: {}\n")
    with pytest.raises(ConfigError) as excinfo:
        load_config(path)
    message = str(excinfo.value)
    valid_list = message.split("(valid:", 1)[1]
    assert "sources" not in valid_list
    assert "dispatch" in valid_list


def test_provenance_does_not_affect_equality(tmp_path: pathlib.Path) -> None:
    a = _repo_with_config(tmp_path / "a", "dispatch:\n  default_limit: 3\n")
    b = _repo_with_config(tmp_path / "b", "dispatch:\n  default_limit: 3\n")
    left, right = load_config(a), load_config(b)
    assert left.sources != right.sources
    assert left == right


def test_layered_records_both_layers_in_merge_order(tmp_path: pathlib.Path) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    global_path = fleet / "config.yaml"
    global_path.write_text("dispatch:\n  default_limit: 9\n", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_path = _repo_with_config(repo_root, "review:\n  require_issue_link: true\n")

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config.sources == (str(global_path), str(repo_path))
    assert config.dispatch.default_limit == 9


def test_layered_never_reports_the_internal_temp_file(tmp_path: pathlib.Path) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text("dispatch:\n  default_limit: 9\n", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config.sources == (str(fleet / "config.yaml"),)
    assert all(pathlib.Path(s).exists() for s in config.sources)


def test_layered_with_no_files_records_nothing(tmp_path: pathlib.Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    config = load_layered_config(
        repo_root, None, fleet_dir_override=str(tmp_path / "absent-fleet")
    )
    assert config == OrchestratorConfig()
    assert config.sources == ()


def test_layered_records_a_present_but_empty_global_layer(
    tmp_path: pathlib.Path,
) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    global_path = fleet / "config.yaml"
    global_path.write_text("", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_path = _repo_with_config(repo_root, "")

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config == OrchestratorConfig()
    assert config.sources == (str(global_path), str(repo_path))


def test_discarded_global_layer_is_not_claimed_as_a_source(
    tmp_path: pathlib.Path,
) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text("not_a_real_section:\n  key: 1\n", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_path = _repo_with_config(repo_root, "dispatch:\n  default_limit: 4\n")

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config.dispatch.default_limit == 4
    assert config.sources == (str(repo_path),)


def test_discarded_global_layer_rescue_reaches_an_empty_bodied_bogus_section(
    tmp_path: pathlib.Path,
) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text("not_a_real_section: {}\n", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_path = _repo_with_config(repo_root, "dispatch:\n  default_limit: 4\n")

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config.dispatch.default_limit == 4
    assert config.sources == (str(repo_path),)


@pytest.mark.parametrize("body", ["{}", "null", "[]", "{key: 1}"])
def test_layered_rejects_unknown_section_regardless_of_body(
    tmp_path: pathlib.Path, body: str
) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text(f"bogus_section: {body}\n", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    with pytest.raises(ConfigError, match="unknown config section"):
        load_layered_config(repo_root, None, fleet_dir_override=str(fleet))


def test_layered_rejects_unknown_per_repo_section_with_empty_body(
    tmp_path: pathlib.Path,
) -> None:
    repo_root = tmp_path / "repo"
    _repo_with_config(repo_root, "bogus_section: {}\n")

    with pytest.raises(ConfigError, match="unknown config section"):
        load_layered_config(repo_root, None, fleet_dir_override=str(tmp_path / "no-fleet"))


def test_layered_control_matches_direct_for_a_valid_section(tmp_path: pathlib.Path) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text("dispatch:\n  default_limit: 3\n", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    direct = load_config(_repo_with_config(tmp_path / "direct", "dispatch:\n  default_limit: 3\n"))
    layered = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert direct.dispatch.default_limit == 3
    assert layered.dispatch.default_limit == 3


def test_layered_still_drops_a_known_section_with_an_empty_body(
    tmp_path: pathlib.Path,
) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text("dispatch: {}\n", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_path = _repo_with_config(repo_root, "review:\n  require_issue_link: true\n")

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config == replace(
        load_config(repo_path), sources=(str(fleet / "config.yaml"), str(repo_path))
    )


def test_layered_control_known_section_unknown_key_already_consistent(
    tmp_path: pathlib.Path,
) -> None:
    direct_path = _repo_with_config(tmp_path / "direct", "dispatch:\n  not_a_real_key: 1\n")
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(direct_path)

    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text("dispatch:\n  not_a_real_key: 1\n", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    with pytest.raises(ConfigError, match="unknown key"):
        load_layered_config(repo_root, None, fleet_dir_override=str(fleet))


def test_layered_merges_worker_section_repo_overrides_global(tmp_path: pathlib.Path) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text(
        "worker:\n  harness: devin-shell\n  model: glm-5-2\n", encoding="utf-8"
    )
    repo_root = tmp_path / "repo"
    _repo_with_config(repo_root, "worker:\n  model: sonnet-5\n")

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config.worker.harness == "devin-shell"
    assert config.worker.model == "sonnet-5"


def test_layered_cross_layer_old_new_conflict_falls_back_to_repo_alone(
    tmp_path: pathlib.Path, caplog: pytest.LogCaptureFixture
) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text("devin:\n  adapter: devin-shell\n", encoding="utf-8")
    repo_root = tmp_path / "repo"
    repo_path = _repo_with_config(repo_root, "worker:\n  harness: claude-code\n")

    with caplog.at_level("WARNING"):
        config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config.worker.harness == "claude-code"
    assert config.sources == (str(repo_path),)
    assert any("global layer was discarded" in record.message for record in caplog.records)


def test_layered_old_keys_in_global_with_no_repo_config_is_fatal(
    tmp_path: pathlib.Path,
) -> None:
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "config.yaml").write_text(
        "devin:\n  adapter: claude-code\nclaude_code:\n  model: claude-opus-4-1\n",
        encoding="utf-8",
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    with pytest.raises(ConfigError, match="unknown key"):
        load_layered_config(repo_root, None, fleet_dir_override=str(fleet))
