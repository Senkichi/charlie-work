"""Tests for the typed, read-only fleet registry reader."""

from __future__ import annotations

import ast
import copy
import dataclasses
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _src_ast import parsed

import charlie_work.fleet_registry as fleet_registry_module
import charlie_work.registered_repos as registered_repos_module
from charlie_work.config import OrchestratorConfig
from charlie_work.fleet_registry import (
    managed_repo_names,
    managed_repo_roots,
    registered_state_dirs,
)
from charlie_work.registered_repos import (
    FleetRegistry,
    RegisteredRepo,
    RegistryLoad,
    Unresolved,
    UnresolvedReason,
    parse_registry,
    read_fleet_registry,
)
from charlie_work.repo_retirement import entry_is_retired

REGISTRY_LOGGER = "charlie_work.fleet_registry"


def _registry_path(tmp_path: Path) -> Path:
    return tmp_path / "fleet" / "fleet.json"


def _registry_from_entries(
    entries: dict[str, Any], *, path: Path, fleet_dir_override: str | None = None
) -> FleetRegistry:
    return FleetRegistry.from_mapping(
        {"version": 1, "repos": entries},
        path=path,
        fleet_dir_override=fleet_dir_override,
    )


def _iso_days_from_now(days: int) -> str:
    return (datetime.now(UTC).replace(microsecond=0) + timedelta(days=days)).isoformat()


def _present(repo: RegisteredRepo | None) -> RegisteredRepo:
    assert repo is not None
    return repo


@pytest.mark.parametrize(
    ("text", "read_error", "expected_load", "detail", "detail_prefix", "repo_count", "malformed"),
    [
        pytest.param(None, None, RegistryLoad.MISSING, "", None, 0, (), id="missing"),
        pytest.param(
            None,
            "OSError: x",
            RegistryLoad.UNREADABLE,
            "OSError: x",
            None,
            0,
            (),
            id="read-error",
        ),
        pytest.param(
            "{",
            None,
            RegistryLoad.UNREADABLE,
            None,
            "invalid JSON:",
            0,
            (),
            id="invalid-json",
        ),
        pytest.param(
            "[]",
            None,
            RegistryLoad.UNREADABLE,
            "top level is not a mapping",
            None,
            0,
            (),
            id="top-level-list",
        ),
        pytest.param("{}", None, RegistryLoad.EMPTY, "", None, 0, (), id="repos-absent"),
        pytest.param('{"repos": {}}', None, RegistryLoad.EMPTY, "", None, 0, (), id="repos-empty"),
        pytest.param(
            '{"repos": []}',
            None,
            RegistryLoad.UNREADABLE,
            "repos is not a mapping",
            None,
            0,
            (),
            id="repos-list",
        ),
        pytest.param(
            '{"repos": null}',
            None,
            RegistryLoad.UNREADABLE,
            "repos is not a mapping",
            None,
            0,
            (),
            id="repos-null",
        ),
        pytest.param(
            '{"repos": {"owner/repo": {"repo_root": "x"}}}',
            None,
            RegistryLoad.OK,
            "",
            None,
            1,
            (),
            id="one-good-entry",
        ),
        pytest.param(
            '{"repos": {"a/b": "x"}}',
            None,
            RegistryLoad.OK,
            "",
            None,
            0,
            ("a/b",),
            id="one-malformed-entry",
        ),
    ],
)
def test_parse_registry_status_matrix(
    text: str | None,
    read_error: str | None,
    expected_load: RegistryLoad,
    detail: str | None,
    detail_prefix: str | None,
    repo_count: int,
    malformed: tuple[str, ...],
    tmp_path: Path,
) -> None:
    registry = parse_registry(
        text,
        path=_registry_path(tmp_path),
        fleet_dir_override=None,
        read_error=read_error,
    )

    assert registry.load is expected_load
    if detail is not None:
        assert registry.detail == detail
    if detail_prefix is not None:
        assert registry.detail.startswith(detail_prefix)
    assert len(registry.repos) == repo_count
    assert registry.malformed_keys == malformed
    if expected_load is not RegistryLoad.OK:
        assert registry.repos == ()


def test_from_mapping_matches_parse_registry(tmp_path: Path) -> None:
    document = {
        "version": 1,
        "repos": {
            "owner/good": {"repo_root": "root", "last_seen": _iso_days_from_now(-1)},
            "owner/bad": "not-an-entry",
        },
    }
    path = _registry_path(tmp_path)

    parsed = parse_registry(json.dumps(document), path=path, fleet_dir_override="fleet-override")
    mapped = FleetRegistry.from_mapping(
        copy.deepcopy(document), path=path, fleet_dir_override="fleet-override"
    )

    assert parsed == mapped


def test_malformed_entries_are_skipped_in_file_order_and_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    entries = {
        "z/bad": "not-an-entry",
        "a/good": {"repo_root": "root"},
        "m/bad": 7,
    }

    with caplog.at_level(logging.WARNING, logger=REGISTRY_LOGGER):
        registry = _registry_from_entries(entries, path=_registry_path(tmp_path))

    assert [repo.key for repo in registry.repos] == ["a/good"]
    assert registry.malformed_keys == ("z/bad", "m/bad")
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == REGISTRY_LOGGER and record.levelno == logging.WARNING
    ]
    assert messages == [
        "fleet registry entry 'z/bad' is not a JSON object (str); skipping it",
        "fleet registry entry 'm/bad' is not a JSON object (int); skipping it",
    ]


@pytest.mark.parametrize("shape", ["absent", "null", "empty-string"])
def test_unrecorded_root_is_none_never_the_cwd(shape: str, tmp_path: Path) -> None:
    entry: dict[str, Any] = {"retired": True}
    if shape == "null":
        entry["repo_root"] = None
    elif shape == "empty-string":
        entry["repo_root"] = ""
    registry = _registry_from_entries({"owner/repo": entry}, path=_registry_path(tmp_path))
    repo = registry.repos[0]

    assert repo.repo_root is None
    assert repo.config_path is None
    unresolved = repo.load_config()
    assert unresolved == Unresolved(UnresolvedReason.NO_REPO_ROOT, "repo_root not recorded")
    assert repo.read_retired() is False


def test_config_path_is_anchored_at_repo_root(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    absolute = tmp_path / "elsewhere" / "custom.yaml"
    entries = {
        "owner/relative": {"repo_root": str(repo_root), "config_path": "nested/custom.yaml"},
        "owner/absolute": {"repo_root": str(repo_root), "config_path": str(absolute)},
        "owner/absent": {"repo_root": str(repo_root)},
        "owner/empty": {"repo_root": str(repo_root), "config_path": ""},
    }

    registry = _registry_from_entries(entries, path=_registry_path(tmp_path))

    assert _present(registry.get("owner/relative")).config_path == (
        repo_root / "nested" / "custom.yaml"
    )
    assert _present(registry.get("owner/absolute")).config_path == absolute
    assert _present(registry.get("owner/absent")).config_path is None
    assert _present(registry.get("owner/empty")).config_path is None


def test_entry_fields_are_carried(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    state_dir = tmp_path / "state"
    entries = {
        "owner/full": {
            "repo_root": str(repo_root),
            "state_dir": str(state_dir),
            "retired": True,
            "last_seen": _iso_days_from_now(-1),
        },
        "owner/no-last-seen": {"repo_root": str(repo_root)},
        "owner/non-string-last-seen": {"repo_root": str(repo_root), "last_seen": 7},
        "owner/non-string-root": {"repo_root": 7},
    }
    override = str(tmp_path / "fleet-override")

    registry = _registry_from_entries(
        entries, path=_registry_path(tmp_path), fleet_dir_override=override
    )

    full = registry.get("owner/full")
    assert full is not None
    assert full.repo_root == repo_root
    assert full.state_dir == state_dir
    assert full.recorded_retired is True
    assert full.last_seen != ""
    assert full.fleet_dir_override == override
    assert _present(registry.get("owner/no-last-seen")).last_seen == ""
    assert _present(registry.get("owner/non-string-last-seen")).last_seen == ""
    assert _present(registry.get("owner/non-string-root")).repo_root == Path("7")


def test_select_orders_oldest_last_seen_first_and_never_seen_last(tmp_path: Path) -> None:
    entries = {
        "owner/new": {"last_seen": _iso_days_from_now(-1)},
        "owner/never-a": {},
        "owner/old": {"last_seen": _iso_days_from_now(-3)},
        "owner/never-b": {},
    }
    registry = _registry_from_entries(entries, path=_registry_path(tmp_path))

    assert [repo.key for repo in registry.select()] == [
        "owner/old",
        "owner/new",
        "owner/never-a",
        "owner/never-b",
    ]


def test_select_explicit_keys_keep_order_and_drop_unknown(tmp_path: Path) -> None:
    registry = _registry_from_entries(
        {"owner/a": {}, "owner/b": {}, "owner/c": {}}, path=_registry_path(tmp_path)
    )

    selected = registry.select(("owner/c", "owner/unknown", "owner/a", "owner/c"))

    assert [repo.key for repo in selected] == ["owner/c", "owner/a", "owner/c"]


@pytest.mark.parametrize(
    ("case", "keys", "expected"),
    [
        pytest.param(
            "mixed", None, ["owner/old", "owner/new", "owner/never"], id="none-selects-all"
        ),
        pytest.param(
            "mixed", (), ["owner/old", "owner/new", "owner/never"], id="empty-tuple-selects-all"
        ),
        pytest.param(
            "mixed",
            ("owner/new", "owner/unknown", "owner/old", "owner/new"),
            ["owner/new", "owner/old", "owner/new"],
            id="explicit-unknown-and-repeat",
        ),
        pytest.param(
            "without-last-seen",
            None,
            ["owner/b", "owner/a", "owner/c"],
            id="entries-without-last-seen",
        ),
        pytest.param(
            "equal-last-seen",
            None,
            ["owner/c", "owner/a", "owner/b"],
            id="equal-last-seen-ties",
        ),
    ],
)
def test_select_matches_select_repos(
    case: str, keys: tuple[str, ...] | None, expected: list[str], tmp_path: Path
) -> None:
    old = _iso_days_from_now(-4)
    new = _iso_days_from_now(-1)
    if case == "mixed":
        entries: dict[str, Any] = {
            "owner/new": {"last_seen": new},
            "owner/never": {},
            "owner/old": {"last_seen": old},
        }
    elif case == "without-last-seen":
        entries = {"owner/a": {}, "owner/b": {"last_seen": new}, "owner/c": {}}
    else:
        entries = {
            "owner/a": {"last_seen": new},
            "owner/b": {"last_seen": new},
            "owner/c": {"last_seen": old},
        }
    document = {"version": 1, "repos": entries}

    typed = FleetRegistry.from_mapping(
        copy.deepcopy(document), path=_registry_path(tmp_path), fleet_dir_override=None
    ).select(keys)

    assert [repo.key for repo in typed] == expected


def _write_repo_config(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_load_config_honours_config_path_and_the_fleet_layer(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    (fleet_dir / "config.yaml").write_text(
        "dispatch:\n  branch_prefix: fleet-branch\n", encoding="utf-8"
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    _write_repo_config(repo_root / "nested" / "custom.yaml", "dispatch:\n  default_limit: 11\n")
    registry = _registry_from_entries(
        {
            "owner/repo": {
                "repo_root": str(repo_root),
                "config_path": "nested/custom.yaml",
            }
        },
        path=fleet_dir / "fleet.json",
        fleet_dir_override=str(fleet_dir),
    )

    config = registry.repos[0].load_config()

    assert isinstance(config, OrchestratorConfig)
    assert config.dispatch.default_limit == 11
    assert config.dispatch.branch_prefix == "fleet-branch"


def test_load_config_reports_each_unresolved_reason(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    missing_root = tmp_path / "missing"
    bad_repo = tmp_path / "bad-repo"
    bad_repo.mkdir()
    bad_config = _write_repo_config(bad_repo / "orchestrator.config.yaml", "dispatch: [unclosed\n")
    registry = _registry_from_entries(
        {
            "owner/no-root": {},
            "owner/missing-root": {"repo_root": str(missing_root)},
            "owner/config-error": {
                "repo_root": str(bad_repo),
                "config_path": str(bad_config),
            },
        },
        path=fleet_dir / "fleet.json",
        fleet_dir_override=str(fleet_dir),
    )

    no_root = _present(registry.get("owner/no-root")).load_config()
    missing = _present(registry.get("owner/missing-root")).load_config()
    config_error = _present(registry.get("owner/config-error")).load_config()

    assert no_root == Unresolved(UnresolvedReason.NO_REPO_ROOT, "repo_root not recorded")
    assert missing == Unresolved(UnresolvedReason.REPO_ROOT_MISSING, str(missing_root))
    assert isinstance(config_error, Unresolved)
    assert config_error.reason is UnresolvedReason.CONFIG_ERROR
    assert config_error.error is not None
    assert config_error.detail.startswith(type(config_error.error).__name__)


def test_load_config_passes_its_fields_to_the_injected_loader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    override = str(tmp_path / "fleet")
    registry = _registry_from_entries(
        {
            "owner/repo": {
                "repo_root": str(repo_root),
                "config_path": "nested/custom.yaml",
            }
        },
        path=_registry_path(tmp_path),
        fleet_dir_override=override,
    )
    repo = registry.repos[0]
    calls: list[tuple[Path, Path | None, str | None]] = []
    loaded = OrchestratorConfig()

    def fake_load(
        root: Path, config_path: Path | None, *, fleet_dir_override: str | None
    ) -> OrchestratorConfig:
        calls.append((root, config_path, fleet_dir_override))
        return loaded

    monkeypatch.setattr("charlie_work.registered_repos.load_layered_config", fake_load)

    result = repo.load_config()

    assert result is loaded
    assert calls == [(repo_root, repo_root / "nested" / "custom.yaml", override)]


def test_load_config_reads_again_on_every_call(tmp_path: Path) -> None:
    fleet_dir = tmp_path / "fleet"
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    config_path = _write_repo_config(
        repo_root / "orchestrator.config.yaml", "dispatch:\n  default_limit: 4\n"
    )
    registry = _registry_from_entries(
        {"owner/repo": {"repo_root": str(repo_root), "config_path": str(config_path)}},
        path=fleet_dir / "fleet.json",
        fleet_dir_override=str(fleet_dir),
    )
    repo = registry.repos[0]

    first = repo.load_config()
    config_path.write_text("dispatch:\n  default_limit: 5\n", encoding="utf-8")
    second = repo.load_config()

    assert isinstance(first, OrchestratorConfig)
    assert isinstance(second, OrchestratorConfig)
    assert first.dispatch.default_limit == 4
    assert second.dispatch.default_limit == 5


@pytest.mark.parametrize(
    "case",
    ["retired-file", "non-retired-file", "invalid-yaml-recorded", "missing-file-recorded"],
)
def test_read_retired_matches_entry_is_retired(case: str, tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    config_path = repo_root / "orchestrator.config.yaml"
    recorded = case in {"invalid-yaml-recorded", "missing-file-recorded"}
    if case == "retired-file":
        config_path.write_text("fleet:\n  retired: true\n", encoding="utf-8")
        expected = True
    elif case == "non-retired-file":
        config_path.write_text("fleet:\n  retired: false\n", encoding="utf-8")
        expected = False
    elif case == "invalid-yaml-recorded":
        config_path.write_text("fleet: [unclosed\n", encoding="utf-8")
        expected = True
    else:
        expected = True
    entry: dict[str, Any] = {
        "repo_root": str(repo_root),
        "config_path": str(config_path),
        "retired": recorded,
    }
    registry = _registry_from_entries({"owner/repo": entry}, path=_registry_path(tmp_path))

    assert registry.repos[0].read_retired() is expected
    assert registry.repos[0].read_retired() == entry_is_retired(entry)


def test_read_fleet_registry_never_raises(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    directory_fleet = tmp_path / "directory-fleet"
    (directory_fleet / "fleet.json").mkdir(parents=True)
    bytes_fleet = tmp_path / "bytes-fleet"
    bytes_fleet.mkdir()
    (bytes_fleet / "fleet.json").write_bytes(b"\xff\xfe\x00")

    with caplog.at_level(logging.WARNING, logger="charlie_work.registered_repos"):
        from_directory = read_fleet_registry(str(directory_fleet))
        from_bytes = read_fleet_registry(str(bytes_fleet))

    assert from_directory.load is RegistryLoad.UNREADABLE
    assert from_bytes.load is RegistryLoad.UNREADABLE
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "charlie_work.registered_repos"
    ]
    assert len(messages) == 2
    assert str(directory_fleet / "fleet.json") in messages[0]
    assert from_directory.detail in messages[0]
    assert str(bytes_fleet / "fleet.json") in messages[1]
    assert from_bytes.detail in messages[1]


def test_value_types_are_frozen(tmp_path: Path) -> None:
    repo = RegisteredRepo(
        key="owner/repo",
        repo_root=None,
        state_dir=None,
        config_path=None,
        recorded_retired=False,
        last_seen="",
        fleet_dir_override=None,
    )
    unresolved = Unresolved(UnresolvedReason.NO_REPO_ROOT, "detail")
    registry = FleetRegistry(_registry_path(tmp_path), RegistryLoad.MISSING, "", ())

    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(repo, "key", "other")
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(unresolved, "detail", "other")
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(registry, "detail", "other")


def test_consumers_read_through_read_fleet_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_json = fleet_dir / "fleet.json"
    repo_root = tmp_path / "repo"
    state_dir = tmp_path / "state"
    document = {
        "version": 1,
        "repos": {
            "owner/active": {
                "repo_root": str(repo_root),
                "state_dir": str(state_dir),
            },
            "owner/rootless": {"state_dir": str(tmp_path / "rootless-state")},
            "bad/malformed": "not-an-entry",
        },
    }
    registry = parse_registry(
        json.dumps(document), path=fleet_json, fleet_dir_override=str(fleet_dir)
    )
    assert not fleet_json.exists()
    monkeypatch.setattr(
        fleet_registry_module,
        "read_fleet_registry",
        lambda _fleet_dir_override: registry,
    )

    assert registered_state_dirs(str(fleet_dir)) == (
        state_dir,
        tmp_path / "rootless-state",
    )
    assert managed_repo_names(str(fleet_dir)) == frozenset({"active", "rootless", "malformed"})
    assert dict(managed_repo_roots(str(fleet_dir))) == {"active": repo_root}


def test_registered_repos_imports_neither_workflow_nor_fleet_registry() -> None:
    path = Path(registered_repos_module.__file__).resolve()
    tree = parsed(path)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")

    assert "charlie_work.workflow" not in imported
    assert "charlie_work.fleet_registry" not in imported
    assert "workflow" not in imported
    assert "fleet_registry" not in imported


def test_fleet_registry_reexports_the_public_names() -> None:
    for name in (
        "FleetRegistry",
        "RegisteredRepo",
        "RegistryLoad",
        "Unresolved",
        "UnresolvedReason",
        "parse_registry",
        "read_fleet_registry",
    ):
        assert getattr(fleet_registry_module, name) is getattr(registered_repos_module, name)
