from __future__ import annotations

import json
from pathlib import Path
from _fakes_github import FakeGitHub
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import (
    OrchestratorApp,
    _parse_review_verdict_from_log,
    _summary_is_vacuous,
)


def test_parse_review_verdict_from_log_extracts_last_fenced_json(tmp_path: Path) -> None:
    log = tmp_path / "review.claude.log"
    log.write_text(
        'Some earlier output\n```json\n{"decision": "blocked", "summary": "old"}\n```\n'
        'Final verdict:\n```json\n{\n  "decision": "approved",\n  "summary": "lgtm",\n  "required_changes": []\n}\n```\n',
        encoding="utf-8",
    )

    verdict = _parse_review_verdict_from_log(log)

    assert verdict is not None
    assert verdict["decision"] == "approved"
    assert verdict["summary"] == "lgtm"
    assert verdict["required_changes"] == []


def test_parse_review_verdict_from_log_extracts_json_after_language_tagged_fence(
    tmp_path: Path,
) -> None:
    log = tmp_path / "review.claude.log"
    log.write_text(
        "Citing the bug:\n```python\ndef broken():\n    return None\n```\n"
        "That's a real problem.\n\n"
        'Final verdict:\n```json\n{\n  "decision": "request_changes",\n'
        '  "summary": "broken() returns None instead of raising",\n'
        '  "required_changes": ["Raise instead of returning None"]\n}\n```\n',
        encoding="utf-8",
    )

    verdict = _parse_review_verdict_from_log(log)

    assert verdict is not None
    assert verdict["decision"] == "request_changes"
    assert verdict["summary"] == "broken() returns None instead of raising"
    assert verdict["required_changes"] == ["Raise instead of returning None"]


def test_parse_review_verdict_from_log_requires_valid_decision(tmp_path: Path) -> None:
    log = tmp_path / "review.claude.log"
    log.write_text(
        '```json\n{"decision": "maybe", "summary": "?"}\n```\n',
        encoding="utf-8",
    )

    assert _parse_review_verdict_from_log(log) is None


def test_parse_review_verdict_from_log_rejects_empty_request_changes_summary(
    tmp_path: Path,
) -> None:
    log = tmp_path / "review.claude.log"
    log.write_text(
        '```json\n{"decision": "request_changes", "summary": "   "}\n```\n',
        encoding="utf-8",
    )

    assert _parse_review_verdict_from_log(log) is None


def test_cross_family_request_changes_verdict_persists_required_changes(
    tmp_path: Path,
) -> None:
    verdict_decision = "request_changes"
    verdict_summary = "file.py:10 has a real bug that breaks X"
    verdict_required_changes = (
        "Fix the off-by-one in file.py:10",
        "Add a regression test for the empty-list case",
    )

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        verdict_decision,
        summary=verdict_summary,
        required_changes=verdict_required_changes,
        verdict_provenance="rescue_review",
    )
    assert result.ok

    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["required_changes"] == [
        "Fix the off-by-one in file.py:10",
        "Add a regression test for the empty-list case",
    ]
    assert decision["summary"] == "file.py:10 has a real bug that breaks X"


def test_cross_family_legacy_path_verdict_with_empty_required_changes_gets_derived(
    tmp_path: Path,
) -> None:
    verdict_decision = "request_changes"
    verdict_summary = "MAJOR issues block merge"
    verdict_required_changes: tuple[str, ...] = ()
    assert verdict_summary and not _summary_is_vacuous(verdict_summary)

    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)

    result = app.record_review(
        456,
        verdict_decision,
        summary=verdict_summary,
        required_changes=verdict_required_changes,
        verdict_provenance="rescue_review",
    )
    assert result.ok is True

    decision = json.loads(
        (paths.prs / "pr-456" / "review-decision.json").read_text(encoding="utf-8")
    )
    assert decision["required_changes"] == [verdict_summary]
    assert decision["findings_channel"] == "derived"
