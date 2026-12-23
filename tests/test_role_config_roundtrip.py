from pathlib import Path

import pytest

from charlie_work.config import (
    _DEFAULT_CLAUDE_MODEL,
    ConfigError,
    build_config_from_data,
    load_config,
)

_EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "examples"


def test_roundtrip_claude_code_example_config() -> None:
    config = load_config(_EXAMPLES_DIR / "orchestrator.config.claude-code.yaml")

    assert config.worker.harness == "claude-code"
    assert config.worker.model == ""
    assert config.reviewer.harness == "claude-code"
    assert config.reviewer.model == _DEFAULT_CLAUDE_MODEL


def test_roundtrip_devin_example_config() -> None:
    config = load_config(_EXAMPLES_DIR / "orchestrator.config.devin.yaml")

    assert config.worker.harness == "devin-shell"
    assert config.worker.model == ""
    assert config.reviewer.harness == "claude-code"
    assert config.reviewer.model == _DEFAULT_CLAUDE_MODEL


def test_roundtrip_pure_new_style_config_loads_cleanly() -> None:
    config = build_config_from_data(
        {
            "worker": {"harness": "devin-shell", "model": "glm-5-2"},
            "reviewer": {"harness": "claude-code", "model": "claude-opus-4-1", "effort": "high"},
        }
    )

    assert config.worker.harness == "devin-shell"
    assert config.worker.model == "glm-5-2"
    assert config.reviewer.harness == "claude-code"
    assert config.reviewer.model == "claude-opus-4-1"
    assert config.reviewer.effort == "high"


def test_roundtrip_legacy_devin_adapter_key_raises() -> None:
    with pytest.raises(
        ConfigError,
        match=r"^devin: expected known keys \(valid: .*\), got unknown key\(s\) adapter$",
    ):
        build_config_from_data(
            {"devin": {"adapter": "claude-shell"}, "worker": {"harness": "devin-shell"}}
        )
