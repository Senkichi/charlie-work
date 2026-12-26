"""Parity pin for the seeded arrangement used by local merge-gate tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from charlie_work.local_issue_files import scan_issues
from charlie_work.state import load_state_locked
from charlie_work.workflow import OrchestratorApp

from _local_gate_async_fixtures import (
    _adopt_and_approve,
    _init_repo,
    _lane_app,
    _make_branch,
    _seed_approved,
)

ISSUE_NUMBER = 7
BRANCH = "agent/issue-7-x"


def _approved_lane(
    repo_root: Path,
    seed: Any,
) -> tuple[OrchestratorApp, Path, str]:
    repo_root.mkdir()
    _init_repo(repo_root)
    issues_dir = repo_root / "docs" / "issues"
    app = _lane_app(repo_root, issues_dir)
    head = _make_branch(repo_root, BRANCH, "a.py", "a = 1\n")
    seed(app, issues_dir, ISSUE_NUMBER, BRANCH, head)
    return app, issues_dir, head


def _normalized_record(record: dict[str, Any], *, repo_root: Path, head: str) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in record.items():
        if key == "reviewed_at":
            normalized[key] = "<reviewed_at>"
        elif key.endswith("_path") and isinstance(value, str):
            normalized[key] = str(Path(value).relative_to(repo_root))
        elif isinstance(value, str):
            normalized[key] = value.replace(head, "<head>")
        else:
            normalized[key] = value
    return normalized


def _assert_seeded_subset_matches_adopted(
    seeded: dict[str, Any],
    adopted: dict[str, Any],
    *,
    seeded_repo_root: Path,
    seeded_head: str,
    adopted_repo_root: Path,
    adopted_head: str,
) -> None:
    missing = sorted(set(seeded) - set(adopted))
    assert missing == []
    mismatches = {}
    for key in sorted(seeded):
        seeded_value = _normalized_record(
            {key: seeded[key]}, repo_root=seeded_repo_root, head=seeded_head
        )[key]
        adopted_value = _normalized_record(
            {key: adopted[key]}, repo_root=adopted_repo_root, head=adopted_head
        )[key]
        if seeded_value != adopted_value:
            mismatches[key] = (seeded_value, adopted_value)
    assert mismatches == {}


def _issue_labels(issues_dir: Path, number: int) -> tuple[str, ...]:
    scan = scan_issues(issues_dir)
    assert scan.problems == ()
    return scan.by_number()[number].labels


def test_seed_approved_matches_the_real_adopted_and_approved_lane(tmp_path: Path) -> None:
    adopted_app, adopted_issues_dir, adopted_head = _approved_lane(
        tmp_path / "adopted", _adopt_and_approve
    )
    seeded_app, seeded_issues_dir, seeded_head = _approved_lane(
        tmp_path / "seeded", _seed_approved
    )

    labels = adopted_app.config.labels
    adopted_labels = _issue_labels(adopted_issues_dir, ISSUE_NUMBER)
    assert adopted_labels == (labels.ready, labels.pr_open)
    assert _issue_labels(seeded_issues_dir, ISSUE_NUMBER) == adopted_labels

    adopted_state = load_state_locked(adopted_app.paths.state_file)
    seeded_state = load_state_locked(seeded_app.paths.state_file)
    key = str(ISSUE_NUMBER)
    _assert_seeded_subset_matches_adopted(
        seeded_state["issues"][key],
        adopted_state["issues"][key],
        seeded_repo_root=seeded_app.repo_root,
        seeded_head=seeded_head,
        adopted_repo_root=adopted_app.repo_root,
        adopted_head=adopted_head,
    )
    _assert_seeded_subset_matches_adopted(
        seeded_state["prs"][key],
        adopted_state["prs"][key],
        seeded_repo_root=seeded_app.repo_root,
        seeded_head=seeded_head,
        adopted_repo_root=adopted_app.repo_root,
        adopted_head=adopted_head,
    )

    adopted_decision = json.loads(
        (adopted_app.paths.prs / f"pr-{ISSUE_NUMBER}" / "review-decision.json").read_text(
            encoding="utf-8"
        )
    )
    seeded_decision = json.loads(
        (seeded_app.paths.prs / f"pr-{ISSUE_NUMBER}" / "review-decision.json").read_text(
            encoding="utf-8"
        )
    )
    assert _normalized_record(
        seeded_decision, repo_root=seeded_app.repo_root, head=seeded_head
    ) == _normalized_record(adopted_decision, repo_root=adopted_app.repo_root, head=adopted_head)
