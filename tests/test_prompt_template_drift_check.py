from __future__ import annotations

from pathlib import Path

import pytest

from charlie_work.config import ApiWorkerConfig, DispatchConfig, OrchestratorConfig, RuntimeConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import (
    OrchestratorApp,
    PromptOverrideDriftError,
    REWORK_PROMPT_KEYS,
    WORKER_PROMPT_KEYS,
    _write_rework_prompt,
    check_prompt_template_drift,
)


def _fake_issue(number: int = 1) -> dict[str, object]:
    return {
        "number": number,
        "title": "Fake issue title",
        "url": f"https://example.test/issues/{number}",
        "body": "Fake issue body.",
    }


def _fake_pr(number: int = 2) -> dict[str, object]:
    return {
        "number": number,
        "title": "Fake PR title",
        "url": f"https://example.test/pull/{number}",
        "headRefName": "agent/issue-1-fake",
    }


def _write_override(directory: Path, name: str, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def test_default_configured_templates_pass_drift_check() -> None:
    assert check_prompt_template_drift(OrchestratorConfig()) == []


def test_drift_check_catches_rework_override_with_stale_placeholder(
    tmp_path: Path,
) -> None:
    override = tmp_path / "prompts"
    _write_override(
        override,
        "rework.md",
        "# Rework PR #$pr_number\n\n$review_summary\n$pr_title $pr_url "
        "$issue_number $branch_name\n",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override)))

    errors = check_prompt_template_drift(config, search_dirs=(override,))

    rework_errors = [e for e in errors if "rework.md" in str(e) and "review_summary" in str(e)]
    assert rework_errors, (
        f"drift check did not flag the stale $review_summary in the rework override; "
        f"got errors: {errors}"
    )
    assert "review_summary" in rework_errors[0].missing


def test_drift_check_catches_worker_override_with_stale_placeholder(
    tmp_path: Path,
) -> None:
    override = tmp_path / "prompts"
    _write_override(
        override,
        "worker.md",
        "# Work on #$issue_number\n\n$definitely_not_supplied $branch_name\n",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override)))

    errors = check_prompt_template_drift(config, search_dirs=(override,))

    worker_errors = [
        e for e in errors if "worker.md" in str(e) and "definitely_not_supplied" in str(e)
    ]
    assert worker_errors, (
        f"drift check did not flag the stale worker placeholder; got errors: {errors}"
    )
    assert "definitely_not_supplied" in worker_errors[0].missing


def test_drift_check_passes_for_valid_subset_override(tmp_path: Path) -> None:
    override = tmp_path / "prompts"
    _write_override(
        override,
        "worker.md",
        "# Work on #$issue_number\n\nBranch: $branch_name\nURL: $issue_url\n",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override)))

    errors = check_prompt_template_drift(config, search_dirs=(override,))

    worker_errors = [e for e in errors if "worker.md" in str(e)]
    assert worker_errors == [], f"a subset override must not be flagged; got: {worker_errors}"


def test_drift_check_reports_every_unsupplied_placeholder(tmp_path: Path) -> None:
    override = tmp_path / "prompts"
    _write_override(
        override,
        "rework.md",
        "$pr_number $review_summary $another_orphan $branch_name\n",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override)))

    errors = check_prompt_template_drift(config, search_dirs=(override,))

    rework_error = next(e for e in errors if "rework.md" in str(e))
    assert set(rework_error.missing) == {"another_orphan", "review_summary"}


def test_drift_check_skips_missing_template_file(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        dispatch=DispatchConfig(worker_template="does-not-exist.md"),
    )

    assert check_prompt_template_drift(config) == []


def test_drift_check_covers_api_worker_template(tmp_path: Path) -> None:
    override = tmp_path / "prompts"
    _write_override(
        override,
        "custom_worker.md",
        "# API work #$issue_number\n\n$stale_api_placeholder\n",
    )
    config = OrchestratorConfig(
        api_worker=ApiWorkerConfig(worker_template="custom_worker.md"),
        runtime=RuntimeConfig(prompts_dir=str(override)),
    )

    errors = check_prompt_template_drift(config, search_dirs=(override,))

    assert any(
        "custom_worker.md" in str(e) and "stale_api_placeholder" in str(e) for e in errors
    ), f"api_worker.worker_template drift not flagged; got: {errors}"


def test_worker_prompt_keys_match_real_writer(tmp_path: Path, monkeypatch) -> None:
    import charlie_work.workflow as workflow_mod

    real_render = workflow_mod.render_prompt
    captured: dict[str, set[str]] = {}

    def capturing_render(template_name, values, **kwargs):
        captured.setdefault(template_name, set()).update(values.keys())
        return real_render(template_name, values, **kwargs)

    monkeypatch.setattr(workflow_mod, "render_prompt", capturing_render)

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    app._write_worker_prompt(_fake_issue())

    api_config = OrchestratorConfig(
        dispatch=DispatchConfig(worker_template="worker_claude_code.md")
    )
    api_paths = runtime_paths(tmp_path, api_config.runtime.state_dir)
    api_app = OrchestratorApp(tmp_path, api_paths, api_config, gh=None)
    api_app._write_worker_prompt(_fake_issue())

    assert set(captured) == {"worker.md", "worker_claude_code.md"}, (
        f"expected both worker templates to be rendered; captured: {sorted(captured)}"
    )
    for template_name, keys in captured.items():
        assert keys == WORKER_PROMPT_KEYS, (
            f"{template_name}: writer supplied keys {sorted(keys)} do not exactly "
            f"match WORKER_PROMPT_KEYS {sorted(WORKER_PROMPT_KEYS)} -- the registry "
            f"has drifted from the real writer (issue #713)."
        )


def test_rework_prompt_keys_match_real_writer(tmp_path: Path, monkeypatch) -> None:
    import charlie_work.rework_prompts as rework_prompts_mod

    real_render = rework_prompts_mod.render_prompt
    captured: dict[str, set[str]] = {}

    def capturing_render(template_name, values, **kwargs):
        captured.setdefault(template_name, set()).update(values.keys())
        return real_render(template_name, values, **kwargs)

    monkeypatch.setattr(rework_prompts_mod, "render_prompt", capturing_render)

    config = OrchestratorConfig()
    state_file = tmp_path / ".var" / "charlie-work" / "state.json"

    _write_rework_prompt(state_file, _fake_pr(), 1, "A dispatch note.", config)

    assert set(captured) == {"rework.md"}, (
        f"expected only rework.md to be rendered; captured: {sorted(captured)}"
    )
    assert captured["rework.md"] == REWORK_PROMPT_KEYS, (
        f"writer supplied keys {sorted(captured['rework.md'])} do not exactly "
        f"match REWORK_PROMPT_KEYS {sorted(REWORK_PROMPT_KEYS)} -- the registry "
        f"has drifted from the real writer (issue #713)."
    )


def test_orchestrator_app_init_raises_on_drift_override(tmp_path: Path) -> None:
    override = tmp_path / "prompts"
    _write_override(
        override,
        "rework.md",
        "# Rework PR #$pr_number\n\n$review_summary\n$pr_title $pr_url "
        "$issue_number $branch_name\n",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override)))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    with pytest.raises(PromptOverrideDriftError) as exc_info:
        OrchestratorApp(tmp_path, paths, config, gh=None)

    assert any("review_summary" in str(e) for e in exc_info.value.errors), (
        f"PromptOverrideDriftError did not name the stale placeholder; "
        f"errors: {exc_info.value.errors}"
    )
    assert "issue #713" in str(exc_info.value)


def test_orchestrator_app_init_passes_for_default_config(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    app = OrchestratorApp(tmp_path, paths, config, gh=None)

    assert app.prompt_dirs == ()


def test_orchestrator_app_init_passes_for_valid_subset_override(tmp_path: Path) -> None:
    override = tmp_path / "prompts"
    _write_override(
        override,
        "worker.md",
        "# Work on #$issue_number\n\nBranch: $branch_name\n",
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(override)))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)

    OrchestratorApp(tmp_path, paths, config, gh=None)
