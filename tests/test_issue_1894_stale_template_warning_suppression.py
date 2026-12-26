from __future__ import annotations

import json
from pathlib import Path

from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub
from _review_fixtures import _make_loop_app


def _pr_dir(tmp_path: Path, pr_number: int) -> Path:
    return tmp_path / ".var" / "charlie-work" / "prs" / f"pr-{pr_number}"


def _plant_packet(
    tmp_path: Path,
    pr_number: int,
    *,
    head_sha: str,
    template_sha: str | None,
) -> Path:
    pr_dir = _pr_dir(tmp_path, pr_number)
    pr_dir.mkdir(parents=True, exist_ok=True)
    pr_json: dict = {"number": pr_number, "headRefOid": head_sha}
    if template_sha is not None:
        pr_json["prompt_template_sha"] = template_sha
    (pr_dir / "pr.json").write_text(json.dumps(pr_json), encoding="utf-8")
    (pr_dir / "review-prompt.md").write_text(
        f"review prompt for PR #{pr_number}", encoding="utf-8"
    )
    return pr_dir


def _pr456(head_sha: str) -> dict:
    return {
        "number": 456,
        "title": "Fix #123: search",
        "url": "https://example.test/pull/456",
        "headRefName": "agent/issue-123-fix-search",
        "headRefOid": head_sha,
        "body": "Closes #123",
        "labels": [],
        "isCrossRepository": False,
    }


def _make_loop_app_with_required_checks(
    tmp_path: Path, *, prs: list[dict], required_checks: tuple[str, ...]
) -> tuple[OrchestratorApp, FakeGitHub]:
    from charlie_work.config import AutoMergeConfig, ReviewConfig

    config = OrchestratorConfig(
        review=ReviewConfig(require_tests_or_rationale=False),
        auto_merge=AutoMergeConfig(required_checks=required_checks, require_approved_review=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    fake_gh = FakeGitHub()
    for pr in prs:
        pr.setdefault("state", "OPEN")
    fake_gh.prs = prs
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    return app, fake_gh


def paths_from_app(app: OrchestratorApp) -> Path:
    return app.paths.state_file


def _events_of_kind(state_path: Path, kind: str) -> list[dict]:
    from charlie_work.instrumentation import query_events

    return query_events(state_path, kind=kind)


def _seed_pr_janitor_blocked_missing_checks(
    app: OrchestratorApp, pr_number: int, issue_number: int
) -> None:
    from charlie_work.state import load_state, save_state, state_lock

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": ["Required check(s) missing: Tests passed"],
            "is_missing_checks_only_block": True,
        }
        save_state(app.paths.state_file, state)


def _seed_pr_blocked(app: OrchestratorApp, pr_number: int, issue_number: int) -> None:
    from charlie_work.state import load_state, save_state, state_lock

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
            "status": "blocked",
        }
        save_state(app.paths.state_file, state)


def _seed_issue_blocked(app: OrchestratorApp, issue_number: int) -> None:
    from charlie_work.state import load_state, save_state, state_lock

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"][str(issue_number)] = {
            "number": issue_number,
            "status": "blocked",
        }
        save_state(app.paths.state_file, state)


def test_loop_skips_template_stale_warning_for_janitor_blocked_missing_checks(
    tmp_path: Path,
) -> None:
    pr = _pr456("sha-same")
    app, fake_gh = _make_loop_app_with_required_checks(
        tmp_path, prs=[pr], required_checks=("Tests passed",)
    )
    current_sha = app._review_template_sha()

    fake_gh.pr_checks = lambda _number: []  # type: ignore[method-assign]

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_pr_janitor_blocked_missing_checks(app, pr_number=456, issue_number=123)
    assert "stale-digest" != current_sha

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]

    app.loop(limit=0)
    app.loop(limit=0)

    assert review_calls.count(456) == 2
    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert not any(e.get("pr_number") == 456 for e in events)


def test_loop_skips_template_stale_warning_for_blocked_pr_record(
    tmp_path: Path,
) -> None:
    from charlie_work.state import load_state

    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])
    current_sha = app._review_template_sha()

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_pr_blocked(app, pr_number=456, issue_number=123)
    assert "stale-digest" != current_sha

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]

    app.loop(limit=0)

    assert review_calls.count(456) == 1
    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert not any(e.get("pr_number") == 456 for e in events)
    assert load_state(app.paths.state_file)["prs"]["456"]["status"] != "blocked"


def test_loop_skips_template_stale_warning_for_blocked_issue_no_pr_record(
    tmp_path: Path,
) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_issue_blocked(app, issue_number=123)

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]

    app.loop(limit=0)

    assert review_calls.count(456) == 1
    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert not any(e.get("pr_number") == 456 for e in events)


def test_loop_skips_template_stale_warning_for_blocked_issue_nonsink_pr(
    tmp_path: Path,
) -> None:
    from charlie_work.state import load_state, save_state, state_lock

    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_issue_blocked(app, issue_number=123)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "reviewing",
        }
        save_state(app.paths.state_file, state)

    app.loop(limit=0)

    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert not any(e.get("pr_number") == 456 for e in events)


def test_loop_blocked_pr_green_janitor_converges_without_warning(
    tmp_path: Path,
) -> None:
    from charlie_work.state import load_state

    pr = _pr456("sha-same")
    pr["body"] = "Closes #123\n\nTests: regression coverage added."
    app, _ = _make_loop_app(tmp_path, prs=[pr])
    current_sha = app._review_template_sha()

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_pr_blocked(app, pr_number=456, issue_number=123)

    app.loop(limit=0)
    app.loop(limit=0)

    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert not any(e.get("pr_number") == 456 for e in events)
    pr_json = json.loads((_pr_dir(tmp_path, 456) / "pr.json").read_text(encoding="utf-8"))
    assert pr_json["prompt_template_sha"] == current_sha
    pr_state = load_state(app.paths.state_file)["prs"]["456"]
    assert pr_state["janitor_ok"] is True
    assert pr_state["janitor_failures"] == []


def test_loop_skips_template_stale_warning_for_swole_blocked_shape(
    tmp_path: Path,
) -> None:
    pr = _pr456("sha-same")
    app, fake_gh = _make_loop_app_with_required_checks(
        tmp_path, prs=[pr], required_checks=("Tests passed",)
    )

    fake_gh.pr_checks = lambda _number: []  # type: ignore[method-assign]

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_pr_janitor_blocked_missing_checks(app, pr_number=456, issue_number=123)
    _seed_issue_blocked(app, issue_number=123)

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]

    app.loop(limit=0)
    app.loop(limit=0)

    assert review_calls.count(456) == 2
    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert not any(e.get("pr_number") == 456 for e in events)


def test_loop_fires_template_stale_warning_for_janitor_blocked_without_flag(
    tmp_path: Path,
) -> None:
    pr = _pr456("sha-same")
    app, fake_gh = _make_loop_app_with_required_checks(
        tmp_path, prs=[pr], required_checks=("Tests passed",)
    )
    current_sha = app._review_template_sha()

    fake_gh.pr_checks = lambda _number: []  # type: ignore[method-assign]

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")

    from charlie_work.state import load_state, save_state, state_lock

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"] = {
            "number": 456,
            "issue_number": 123,
            "status": "janitor_blocked",
            "janitor_ok": False,
            "janitor_failures": ["PR is marked as draft"],
        }
        save_state(app.paths.state_file, state)
    assert "stale-digest" != current_sha

    app.loop(limit=0)
    app.loop(limit=0)

    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert sum(1 for e in events if e.get("pr_number") == 456) == 1


def test_loop_janitor_blocked_missing_checks_heals_when_check_appears(
    tmp_path: Path,
) -> None:
    pr = _pr456("sha-same")
    app, fake_gh = _make_loop_app_with_required_checks(
        tmp_path, prs=[pr], required_checks=("Tests passed",)
    )
    current_sha = app._review_template_sha()

    checks_sequence: list[list[dict]] = [
        [],
        [{"name": "Tests passed", "state": "SUCCESS"}],
    ]
    checks_calls: list[int] = []

    def fake_pr_checks(number: int) -> list[dict]:
        checks_calls.append(number)
        return checks_sequence[min(len(checks_calls) - 1, len(checks_sequence) - 1)]

    fake_gh.pr_checks = fake_pr_checks  # type: ignore[method-assign]

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_pr_janitor_blocked_missing_checks(app, pr_number=456, issue_number=123)

    app.loop(limit=0)
    app.loop(limit=0)

    pr_json_path = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456" / "pr.json"
    pr_json = json.loads(pr_json_path.read_text(encoding="utf-8"))
    assert pr_json["prompt_template_sha"] == current_sha
    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert not any(e.get("pr_number") == 456 for e in events)
