from __future__ import annotations

from pathlib import Path
from typing import Any
from _fakes_github import FakeGitHub
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp


def test_is_base_currency_gated_protection_raises_never_lowers_config(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    strict_true = {"required_status_checks": {"strict": True}}
    strict_false = {"required_status_checks": {"strict": False}}

    cases: list[tuple[bool, dict[str, Any] | None, bool]] = [
        (True, strict_false, True),
        (False, strict_true, True),
        (True, strict_true, True),
        (False, strict_false, False),
        (True, None, True),
        (False, None, False),
    ]

    for require_current_base, payload, expected in cases:
        config = OrchestratorConfig(
            auto_merge=AutoMergeConfig(
                require_current_base=require_current_base,
                update_open_prs=True,
            )
        )
        paths = runtime_paths(tmp_path, config.runtime.state_dir)
        fake_gh = FakeGitHub()
        if payload is not None:
            fake_gh.branch_protection_overrides["main"] = payload
        app = OrchestratorApp(tmp_path, paths, config, fake_gh)
        assert app._is_base_currency_gated("main") is expected, (
            f"require_current_base={require_current_base} payload={payload!r}"
        )


def test_is_base_currency_gated_skips_protection_read_when_config_requires(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    fake_gh.branch_protection_overrides["main"] = {"required_status_checks": {"strict": False}}
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app._is_base_currency_gated("main") is True
    assert fake_gh.branch_protection_calls == []


def test_is_base_freshness_required_fails_closed_when_protection_raises(tmp_path: Path) -> None:
    class ExplodingProtectionGitHub(FakeGitHub):
        def branch_protection(self, base: str) -> dict[str, Any] | None:
            raise RuntimeError("simulated network failure")

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = ExplodingProtectionGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app._is_base_freshness_required("main") is True


def test_is_base_freshness_required_fails_closed_when_protection_read_errors(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app._is_base_freshness_required("main") is True


def test_is_base_freshness_required_fails_closed_on_malformed_protection_payload(
    tmp_path: Path,
) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    malformed_payloads: list[dict[str, Any]] = [
        {},
        {"required_status_checks": {}},
        {"required_status_checks": {"strict": "yes"}},
        {"required_status_checks": None},
        {"enforce_admins": {"enabled": True}},
    ]
    for payload in malformed_payloads:
        fake_gh = FakeGitHub()
        fake_gh.branch_protection_overrides["main"] = payload
        app = OrchestratorApp(tmp_path, paths, config, fake_gh)
        assert app._is_base_freshness_required("main") is True, f"payload={payload!r}"


def test_is_base_freshness_required_bidirectional_config_fallback(tmp_path: Path) -> None:
    from charlie_work.config import AutoMergeConfig

    config = OrchestratorConfig(auto_merge=AutoMergeConfig(require_current_base=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    assert app._is_base_freshness_required("main") is False
