"""The last small fleet.json readers go through the typed registry (issue #3480)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from charlie_work import fleet_registry as fleet_registry_module
from charlie_work import layout
from charlie_work.ci_fleet_env_strip import fleet_provider_key_names
from charlie_work.dashboard import serve
from charlie_work.dashboard.theme import DriftResult
from charlie_work.doctor import _check_fleet_supervisor
from charlie_work.fleet_registry import parse_registry


def _provider_yaml(key_name: str) -> str:
    return (
        "api_worker:\n"
        "  providers:\n"
        "    test-provider:\n"
        "      base_url: https://example.invalid/anthropic\n"
        f"      api_key_env: {key_name}\n"
        "      model: test-model\n"
        "      input_usd_per_mtok: 3.0\n"
        "      output_usd_per_mtok: 15.0\n"
    )


def _repo(tmp_path: Path, name: str, config_text: str) -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "orchestrator.config.yaml").write_text(config_text, encoding="utf-8")
    return root


def test_env_strip_reads_through_read_fleet_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo(tmp_path, "repo", _provider_yaml("TYPED_REGISTRY_PROVIDER_KEY"))
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    registry_path = fleet_dir / layout.FLEET_REGISTRY_FILENAME
    document = {"repos": {"owner/repo": {"repo_root": str(repo)}}}
    registry = parse_registry(
        json.dumps(document), path=registry_path, fleet_dir_override=str(fleet_dir)
    )
    monkeypatch.setattr(
        fleet_registry_module,
        "read_fleet_registry",
        lambda _fleet_dir_override: registry,
    )

    assert "TYPED_REGISTRY_PROVIDER_KEY" in fleet_provider_key_names(str(fleet_dir))


def test_env_strip_names_a_malformed_entry(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    (fleet_dir / layout.GLOBAL_CONFIG_FILENAME).write_text(
        _provider_yaml("GLOBAL_PROVIDER_KEY"), encoding="utf-8"
    )
    (fleet_dir / layout.FLEET_REGISTRY_FILENAME).write_text(
        json.dumps({"repos": {"owner/x": "text"}}), encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING, logger="charlie_work.ci_fleet_env_strip"):
        names = fleet_provider_key_names(str(fleet_dir))

    assert names == {"GLOBAL_PROVIDER_KEY"}
    assert "owner/x" in caplog.text
    assert "entry is not a JSON object" in caplog.text


def test_fleet_supervisor_check_reads_through_read_fleet_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    registry_path = fleet_dir / layout.FLEET_REGISTRY_FILENAME
    document = {"repos": {"owner/no-state": {"repo_root": str(tmp_path)}}}
    registry = parse_registry(
        json.dumps(document), path=registry_path, fleet_dir_override=str(fleet_dir)
    )
    monkeypatch.setattr(
        "charlie_work.doctor.read_fleet_registry",
        lambda _fleet_dir_override: registry,
        raising=False,
    )
    records: list[tuple[str, bool, str, str]] = []

    def add(name: str, ok: bool, detail: str, *, severity: str = "error") -> None:
        records.append((name, ok, detail, severity))

    _check_fleet_supervisor(add, fleet_dir_override=str(fleet_dir))

    assert len(records) == 1
    name, ok, detail, _severity = records[0]
    assert name == "fleet supervisor"
    assert ok is False
    assert "owner/no-state" in detail


def test_theme_drift_reads_through_read_fleet_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    swole_root = tmp_path / "swole"
    swole_root.mkdir()
    fleet_dir = tmp_path / "fleet"
    registry_path = fleet_dir / layout.FLEET_REGISTRY_FILENAME
    document = {"repos": {"owner/swole": {"repo_root": str(swole_root)}}}
    registry = parse_registry(json.dumps(document), path=registry_path, fleet_dir_override=None)
    monkeypatch.setattr(
        fleet_registry_module,
        "read_fleet_registry",
        lambda _fleet_dir_override: registry,
    )
    seen: list[Any] = []

    def fake_swole_drift(root: Any) -> DriftResult:
        seen.append(root)
        return DriftResult("in_sync")

    monkeypatch.setattr(serve, "swole_drift", fake_swole_drift)

    serve._log_theme_drift(None)

    assert seen == [swole_root]
