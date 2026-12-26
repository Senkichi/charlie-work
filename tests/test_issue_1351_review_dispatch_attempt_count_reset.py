from __future__ import annotations

from pathlib import Path

from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub

_PR = 456
_ISSUE = 123
_HEAD = "sha-abc123"


def _app(tmp_path: Path, *, max_attempts: int = 3) -> OrchestratorApp:
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(
            enabled=True, max_review_dispatch_attempts=max_attempts
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    return OrchestratorApp(tmp_path, paths, config, FakeGitHub())


def _seed(
    app: OrchestratorApp,
    *,
    attempt_count: int,
    last_head: str | None,
    extra: dict | None = None,
) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        entry = {
            "number": _PR,
            "issue_number": _ISSUE,
            "review_dispatch_attempt_count": attempt_count,
        }
        if last_head is not None:
            entry["review_dispatch_attempt_last_head"] = last_head
        if extra:
            entry.update(extra)
        state["prs"][str(_PR)] = entry
        save_state(app.paths.state_file, state)


def _claim_increment(app: OrchestratorApp) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        pr_state = state["prs"].get(str(_PR), {})
        pr_state["review_dispatch_attempt_count"] = (
            int(pr_state.get("review_dispatch_attempt_count", 0)) + 1
        )
        state["prs"][str(_PR)] = pr_state
        save_state(app.paths.state_file, state)


def test_review_same_head_preserves_dispatch_attempt_count(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _seed(app, attempt_count=2, last_head=_HEAD)

    result = app.review(_PR)

    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert state["prs"][str(_PR)]["review_dispatch_attempt_count"] == 2
    assert state["prs"][str(_PR)]["review_dispatch_attempt_last_head"] == _HEAD


def test_review_new_head_resets_dispatch_attempt_count(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _seed(app, attempt_count=2, last_head="sha-old")

    result = app.review(_PR)

    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert state["prs"][str(_PR)]["review_dispatch_attempt_count"] == 0
    assert state["prs"][str(_PR)]["review_dispatch_attempt_last_head"] == _HEAD


def test_review_first_packet_resets_dispatch_attempt_count(tmp_path: Path) -> None:
    app = _app(tmp_path)
    _seed(app, attempt_count=2, last_head=None)

    result = app.review(_PR)

    assert result.ok is True
    state = load_state(app.paths.state_file)
    assert state["prs"][str(_PR)]["review_dispatch_attempt_count"] == 0
    assert state["prs"][str(_PR)]["review_dispatch_attempt_last_head"] == _HEAD


def test_review_repeated_same_head_calls_accumulate_to_cap(tmp_path: Path) -> None:
    app = _app(tmp_path, max_attempts=3)
    _seed(app, attempt_count=0, last_head=None)

    app.review(_PR)
    _claim_increment(app)
    assert load_state(app.paths.state_file)["prs"][str(_PR)]["review_dispatch_attempt_count"] == 1

    app.review(_PR)
    state = load_state(app.paths.state_file)
    assert state["prs"][str(_PR)]["review_dispatch_attempt_count"] == 1
    _claim_increment(app)
    assert load_state(app.paths.state_file)["prs"][str(_PR)]["review_dispatch_attempt_count"] == 2

    app.review(_PR)
    state = load_state(app.paths.state_file)
    assert state["prs"][str(_PR)]["review_dispatch_attempt_count"] == 2
    _claim_increment(app)
    assert load_state(app.paths.state_file)["prs"][str(_PR)]["review_dispatch_attempt_count"] == 3
