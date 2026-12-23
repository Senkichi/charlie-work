from __future__ import annotations

import ast
import tempfile
from pathlib import Path

import yaml

from charlie_work import layout
from charlie_work.config import OrchestratorConfig, build_config_from_data, load_config
from charlie_work.global_config import load_layered_config, peek_runtime_state_dir


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_repo_overrides_global_on_overlapping_key(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    global_path = _write(
        fleet / "config.yaml",
        "dispatch:\n  default_limit: 9\n  order: oldest\n",
    )
    repo_root = tmp_path / "repo"
    repo_path = _write(repo_root / "orchestrator.config.yaml", "dispatch:\n  default_limit: 3\n")

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config.dispatch.default_limit == 3
    assert config.dispatch.order == OrchestratorConfig().dispatch.order
    assert config.sources == (str(global_path), str(repo_path))


def test_global_only_layer_value_flows_through(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    global_path = _write(fleet / "config.yaml", "dispatch:\n  default_limit: 42\n")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    assert config.dispatch.default_limit == 42
    assert config.sources == (str(global_path),)


def test_repo_only_layer_value_flows_through(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_path = _write(repo_root / "orchestrator.config.yaml", "dispatch:\n  default_limit: 7\n")

    config = load_layered_config(
        repo_root, None, fleet_dir_override=str(tmp_path / "no-such-fleet-dir")
    )

    assert config.dispatch.default_limit == 7
    assert config == load_config(repo_path)
    assert config.sources == (str(repo_path),)


def test_no_layers_matches_bare_defaults(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    config = load_layered_config(
        repo_root, None, fleet_dir_override=str(tmp_path / "no-such-fleet-dir")
    )

    assert config == OrchestratorConfig()
    assert config.sources == ()


def test_layered_merge_leaves_no_temp_file(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    _write(fleet / "config.yaml", "dispatch:\n  default_limit: 9\n")
    repo_root = tmp_path / "repo"
    _write(repo_root / "orchestrator.config.yaml", "review:\n  require_issue_link: true\n")

    tmp_dir = Path(tempfile.gettempdir())
    before = {p.name for p in tmp_dir.glob("*.yaml")}

    load_layered_config(repo_root, None, fleet_dir_override=str(fleet))

    after = {p.name for p in tmp_dir.glob("*.yaml")}
    assert after == before, f"layered config load leaked temp file(s): {after - before}"


def _imported_module_names(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_imported_module_names_detects_every_import_form() -> None:
    for snippet in (
        "import tempfile",
        "import tempfile as tf",
        "from tempfile import NamedTemporaryFile",
        "def f():\n    import tempfile\n",
        "def f():\n    from tempfile import mkstemp\n",
    ):
        assert "tempfile" in _imported_module_names(snippet), (
            f"detector blind to this import form, so the guard below would "
            f"pass against it: {snippet!r}"
        )
    assert "tempfile" not in _imported_module_names('"""explains why tempfile is gone."""')


def test_global_config_module_does_not_use_tempfile() -> None:
    import charlie_work.global_config as global_config_module

    source = Path(global_config_module.__file__).read_text(encoding="utf-8")
    assert "tempfile" not in _imported_module_names(source)


def test_build_config_from_data_matches_load_config_on_disk(tmp_path: Path) -> None:
    data = {
        "api_worker": {
            "providers": {
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key_env": "ANTHROPIC_API_KEY",
                    "model": "claude-sonnet",
                    "input_usd_per_mtok": 3.0,
                    "output_usd_per_mtok": 15.0,
                },
            },
            "budget": {"max_usd_per_session": 2.5},
        },
        "dispatch": {
            "default_limit": 5,
            "materialize_dirs": ["a", "b"],
            "injected_paths": ["x/y", "z"],
        },
        "post_mortem": {"signature_rules": [{"pattern": "OOM", "kind": "oom"}]},
    }
    path = tmp_path / "orchestrator.config.yaml"
    path.write_text(yaml.dump(data), encoding="utf-8")

    from_dict = build_config_from_data(data)
    from_disk = load_config(path)

    assert from_dict == from_disk


def test_build_config_from_data_does_not_mutate_its_input(tmp_path: Path) -> None:
    data = {
        "api_worker": {
            "providers": {
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key_env": "ANTHROPIC_API_KEY",
                    "model": "claude-sonnet",
                    "input_usd_per_mtok": 3.0,
                    "output_usd_per_mtok": 15.0,
                },
            },
            "budget": {"max_usd_per_session": 1.0},
        },
        "dispatch": {"default_limit": 5},
    }
    import copy

    before = copy.deepcopy(data)

    build_config_from_data(data)

    assert data == before


def test_peek_runtime_state_dir_defaults_without_layers(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    assert (
        peek_runtime_state_dir(repo_root, fleet_dir_override=str(tmp_path / "fleet"))
        == layout.DEFAULT_STATE_DIR
    )


def test_peek_runtime_state_dir_global_layer_only(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    _write(fleet / "config.yaml", "runtime:\n  state_dir: .var/fleet-state\n")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    assert peek_runtime_state_dir(repo_root, fleet_dir_override=str(fleet)) == ".var/fleet-state"


def test_peek_runtime_state_dir_repo_layer_wins(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    _write(fleet / "config.yaml", "runtime:\n  state_dir: .var/fleet-state\n")
    repo_root = tmp_path / "repo"
    _write(
        repo_root / "orchestrator.config.yaml",
        "runtime:\n  state_dir: .var/repo-state\n",
    )
    assert peek_runtime_state_dir(repo_root, fleet_dir_override=str(fleet)) == ".var/repo-state"


def test_peek_runtime_state_dir_returns_absolute_value_verbatim(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    _write(fleet / "config.yaml", "runtime:\n  state_dir: C:/abs/state-root\n")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    assert peek_runtime_state_dir(repo_root, fleet_dir_override=str(fleet)) == "C:/abs/state-root"


def test_peek_runtime_state_dir_tolerates_malformed_global_layer(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    _write(fleet / "config.yaml", "runtime:\n  state_dir: [not: closed\n")
    repo_root = tmp_path / "repo"
    _write(
        repo_root / "orchestrator.config.yaml",
        "runtime:\n  state_dir: .var/repo-state\n",
    )
    assert peek_runtime_state_dir(repo_root, fleet_dir_override=str(fleet)) == ".var/repo-state"


def test_peek_runtime_state_dir_tolerates_missing_and_non_dict(tmp_path: Path) -> None:
    fleet = tmp_path / "fleet"
    _write(fleet / "config.yaml", "- this\n- is\n- a list\n")
    repo_root = tmp_path / "repo"
    _write(
        repo_root / "orchestrator.config.yaml",
        "runtime:\n  state_dir: 42\n",
    )
    assert (
        peek_runtime_state_dir(repo_root, fleet_dir_override=str(fleet))
        == layout.DEFAULT_STATE_DIR
    )
