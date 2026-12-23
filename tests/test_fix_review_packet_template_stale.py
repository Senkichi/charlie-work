from __future__ import annotations

import json
from pathlib import Path

from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.prompts import prompt_template_digest

from charlie_work.workflow import OrchestratorApp

from _fakes_github import FakeGitHub
from _review_fixtures import _make_loop_app


def _write(directory: Path, name: str, text: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def _pr_dir(tmp_path: Path, pr_number: int) -> Path:
    return tmp_path / ".var" / "charlie-work" / "prs" / f"pr-{pr_number}"


def _plant_packet(
    tmp_path: Path,
    pr_number: int,
    *,
    head_sha: str,
    template_sha: str | None,
    decision: dict | None = None,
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
    if decision is not None:
        (pr_dir / "review-decision.json").write_text(json.dumps(decision), encoding="utf-8")
    return pr_dir


def test_digest_changes_when_template_text_changes(tmp_path: Path) -> None:
    _write(tmp_path, "review.md", "# Review PR #$pr_number\n")
    digest_a = prompt_template_digest("review.md", search_dirs=(tmp_path,))
    _write(tmp_path, "review.md", "# Review PR #$pr_number (revised)\n")
    digest_b = prompt_template_digest("review.md", search_dirs=(tmp_path,))
    assert digest_a != digest_b
    assert len(digest_a) == 64


def test_digest_changes_when_referenced_section_partial_changes(tmp_path: Path) -> None:
    _write(tmp_path / "worker_sections", "scope_contract.md", "Scope for $branch_name.\n")
    _write(tmp_path, "review.md", "# Review #$pr_number\n\n$section_scope_contract\n")
    digest_a = prompt_template_digest("review.md", search_dirs=(tmp_path,))
    _write(tmp_path / "worker_sections", "scope_contract.md", "Scope for $branch_name (v2).\n")
    digest_b = prompt_template_digest("review.md", search_dirs=(tmp_path,))
    assert digest_a != digest_b


def test_digest_ignores_unreferenced_section_partial(tmp_path: Path) -> None:
    _write(tmp_path / "worker_sections", "unused.md", "Needs $long_gone_variable.\n")
    _write(tmp_path, "review.md", "# Review #$pr_number\n")
    digest_a = prompt_template_digest("review.md", search_dirs=(tmp_path,))
    _write(tmp_path / "worker_sections", "unused.md", "Completely different text now.\n")
    digest_b = prompt_template_digest("review.md", search_dirs=(tmp_path,))
    assert digest_a == digest_b


def test_digest_is_deterministic(tmp_path: Path) -> None:
    _write(tmp_path / "worker_sections", "scope_contract.md", "Scope.\n")
    _write(tmp_path, "review.md", "# Review #$pr_number\n\n$section_scope_contract\n")
    a = prompt_template_digest("review.md", search_dirs=(tmp_path,))
    b = prompt_template_digest("review.md", search_dirs=(tmp_path,))
    assert a == b


def test_digest_repo_local_override_wins_over_package_default(tmp_path: Path) -> None:
    package_digest = prompt_template_digest("review.md")
    _write(tmp_path, "review.md", "# Override #$pr_number\n")
    override_digest = prompt_template_digest("review.md", search_dirs=(tmp_path,))
    assert override_digest != package_digest


def test_review_stamps_prompt_template_sha_into_pr_json(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, FakeGitHub())

    result = app.review(456)
    assert result.ok is True

    pr_json_path = paths.prs / "pr-456" / "pr.json"
    pr_json = json.loads(pr_json_path.read_text(encoding="utf-8"))
    assert "prompt_template_sha" in pr_json
    assert pr_json["prompt_template_sha"] == prompt_template_digest("review.md")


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


def test_loop_regenerates_same_head_packet_when_template_stale(tmp_path: Path) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])
    current_sha = app._review_template_sha()

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]
    result = app.loop(limit=0)

    assert 456 in review_calls
    assert result.data["skipped_reviews"] == 0
    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert any(e.get("pr_number") == 456 for e in events)
    assert "stale-digest" != current_sha


def _seed_pr_escalated(app: OrchestratorApp, pr_number: int, issue_number: int) -> None:
    from charlie_work.state import load_state, save_state, state_lock

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"][str(pr_number)] = {
            "number": pr_number,
            "issue_number": issue_number,
            "status": "escalated",
            "escalation_reason": "test_escalation",
        }
        state["issues"][str(issue_number)] = {
            "number": issue_number,
            "status": "escalated",
            "escalation_reason": "test_escalation",
        }
        save_state(app.paths.state_file, state)


def _seed_issue_escalated(app: OrchestratorApp, issue_number: int) -> None:
    from charlie_work.state import load_state, save_state, state_lock

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["issues"][str(issue_number)] = {
            "number": issue_number,
            "status": "escalated",
            "escalation_reason": "test_escalation",
        }
        save_state(app.paths.state_file, state)


def test_loop_skips_template_stale_warning_for_escalated_pr(tmp_path: Path) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])
    current_sha = app._review_template_sha()

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_pr_escalated(app, pr_number=456, issue_number=123)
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


def test_loop_skips_template_stale_warning_for_issue_escalated(tmp_path: Path) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])
    current_sha = app._review_template_sha()

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_issue_escalated(app, issue_number=123)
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


def test_loop_regenerates_template_stale_after_unescalate(tmp_path: Path) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])
    current_sha = app._review_template_sha()

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_pr_escalated(app, pr_number=456, issue_number=123)
    assert "stale-digest" != current_sha

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]
    app.loop(limit=0)
    assert 456 in review_calls
    assert not any(
        e.get("pr_number") == 456
        for e in _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    )

    from charlie_work.state import load_state, save_state, state_lock

    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["456"]["status"] = "reviewing"
        state["issues"]["123"]["status"] = "reviewing"
        save_state(app.paths.state_file, state)

    app.loop(limit=0)
    assert review_calls.count(456) == 2
    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert any(e.get("pr_number") == 456 for e in events)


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


def test_loop_refreshes_janitor_diagnostics_for_escalated_pr_with_stale_packet(
    tmp_path: Path,
) -> None:
    from charlie_work.state import load_state

    pr = _pr456("sha-same")
    app, fake_gh = _make_loop_app_with_required_checks(
        tmp_path, prs=[pr], required_checks=("Tests passed",)
    )
    current_sha = app._review_template_sha()

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha="stale-digest")
    _seed_pr_escalated(app, pr_number=456, issue_number=123)
    assert "stale-digest" != current_sha

    checks_sequence: list[list[dict]] = [
        [{"name": "Tests passed", "state": "FAILURE"}],
        [{"name": "Tests passed", "state": "SUCCESS"}],
    ]
    checks_calls: list[int] = []

    def fake_pr_checks(number: int) -> list[dict]:
        checks_calls.append(number)
        return checks_sequence[min(len(checks_calls) - 1, len(checks_sequence) - 1)]

    fake_gh.pr_checks = fake_pr_checks  # type: ignore[method-assign]

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]

    app.loop(limit=0)
    assert 456 in review_calls
    state_after_pass1 = load_state(app.paths.state_file)
    pr_state_1 = state_after_pass1["prs"]["456"]
    assert pr_state_1.get("janitor_ok") is False
    assert pr_state_1.get("janitor_failures")

    app.loop(limit=0)
    assert review_calls.count(456) == 2
    state_after_pass2 = load_state(app.paths.state_file)
    pr_state_2 = state_after_pass2["prs"]["456"]
    assert pr_state_2.get("janitor_ok") is True
    assert pr_state_2.get("janitor_failures") == []

    events = _events_of_kind(paths_from_app(app), "review_packet_template_stale")
    assert not any(e.get("pr_number") == 456 for e in events)


def test_loop_skips_same_head_packet_when_template_matches(tmp_path: Path) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])
    current_sha = app._review_template_sha()

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha=current_sha)

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]
    result = app.loop(limit=0)

    assert 456 not in review_calls
    assert result.data["skipped_reviews"] == 1


def test_loop_treats_legacy_packet_without_digest_as_current(tmp_path: Path) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])

    _plant_packet(tmp_path, 456, head_sha="sha-same", template_sha=None)

    review_calls: list[int] = []
    original_review = app.review

    def tracking_review(pr_number: int) -> object:
        review_calls.append(pr_number)
        return original_review(pr_number)

    app.review = tracking_review  # type: ignore[method-assign]
    result = app.loop(limit=0)

    assert 456 not in review_calls
    assert result.data["skipped_reviews"] == 1


def test_review_queue_skips_template_stale_pending_packet(tmp_path: Path) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])
    current_sha = app._review_template_sha()

    _plant_packet(
        tmp_path,
        456,
        head_sha="sha-same",
        template_sha="stale-digest",
        decision={"decision": "pending", "reviewed_head_sha": None},
    )

    result = app.review_queue()
    queue = result.data.get("queue", [])
    assert not any(entry["pr"] == 456 for entry in queue)
    assert "stale-digest" != current_sha


def test_review_queue_skips_template_stale_stale_decision_packet(tmp_path: Path) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])

    _plant_packet(
        tmp_path,
        456,
        head_sha="sha-same",
        template_sha="stale-digest",
        decision={"decision": "approved", "reviewed_head_sha": "sha-old"},
    )

    result = app.review_queue()
    queue = result.data.get("queue", [])
    assert not any(entry["pr"] == 456 for entry in queue)


def test_review_queue_includes_pending_packet_when_template_matches(tmp_path: Path) -> None:
    pr = _pr456("sha-same")
    app, _ = _make_loop_app(tmp_path, prs=[pr])
    current_sha = app._review_template_sha()

    _plant_packet(
        tmp_path,
        456,
        head_sha="sha-same",
        template_sha=current_sha,
        decision={"decision": "pending", "reviewed_head_sha": None},
    )

    result = app.review_queue()
    queue = result.data.get("queue", [])
    assert any(entry["pr"] == 456 for entry in queue)


def paths_from_app(app: OrchestratorApp) -> Path:
    return app.paths.state_file


def _events_of_kind(state_path: Path, kind: str) -> list[dict]:
    from charlie_work.instrumentation import query_events

    return query_events(state_path, kind=kind)
