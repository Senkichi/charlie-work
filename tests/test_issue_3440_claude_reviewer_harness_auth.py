"""Issue #3440: Claude Code reviewer authentication failures are harness faults.

The incident stream has one synthetic ``authentication_failed`` assistant event
and an erroring terminal result whose placeholder subtype is ``success``. These
tests pin that the structured shape is a harness-auth launch failure, never a
mid-session review attempt, and that the reviewer role chain moves past the dead
credential.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from _fakes_github import FakeGitHub
from _helpers import _init_git_repo
from _review_fixtures import (
    _fake_claude_worker_record,
    _make_dead_review_sidecar,
    _set_review_dispatched_state,
    _write_review_packet,
)
from charlie_work import adapter_fate_profile, role_quota_ledger
from charlie_work.config import OrchestratorConfig, ReviewDispatchConfig, ReviewerRoleConfig
from charlie_work.instrumentation import query_events
from charlie_work.paths import runtime_paths
from charlie_work.role_chain import RoleEntry
from charlie_work.stalled_review_reap import _detect_and_handle_stalled_reviews
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.throttle_signatures import (
    HARNESS_AUTH_FAILED_KIND,
    claude_harness_auth_evidence,
)
from charlie_work.verdict_parsing import (
    _extract_review_session_summary,
    _extract_terminating_cause,
)
from charlie_work.workflow import OrchestratorApp
from charlie_work.write_gate import WriteGate

FIXTURE = Path(__file__).parent / "fixtures" / "claude_code_auth_failed_stream.jsonl"
CLAUDE = RoleEntry("claude-code", "claude-sonnet-5-5")
DEVIN_FALLBACK = RoleEntry("devin-shell", "swe-2")


def _stream() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def test_structured_claude_authentication_failure_is_harness_auth_evidence() -> None:
    evidence = claude_harness_auth_evidence(_stream())

    assert evidence is not None
    assert "authentication_failed" in evidence


def test_nearby_error_shapes_are_not_harness_auth_evidence() -> None:
    generic_result = {
        "type": "result",
        "subtype": "error_during_execution",
        "is_error": True,
        "terminal_reason": "api_error",
        "api_error_status": None,
        "num_turns": 1,
    }
    assert claude_harness_auth_evidence(json.dumps(generic_result)) is None

    # A synthetic authentication event after real turns is not a launch-time
    # dead credential: the session had already done work, so it must remain a
    # PR-level death rather than a harness-auth launch failure.
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": "reviewing"}],
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                },
            }
        ),
        _stream().splitlines()[0],
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "is_error": True,
                "terminal_reason": "api_error",
                "api_error_status": None,
                "num_turns": 2,
            }
        ),
    ]
    assert claude_harness_auth_evidence("\n".join(lines)) is None


def test_claude_code_profile_classifies_the_structured_failure(tmp_path: Path) -> None:
    log = tmp_path / "issue-7.claude.log"
    log.write_text(_stream(), encoding="utf-8")

    profile = adapter_fate_profile.profile_for("claude-code")
    assert profile is not None
    assert profile.harness_auth_evidence is not None
    assert adapter_fate_profile.classify_for("claude-code", log) == (
        HARNESS_AUTH_FAILED_KIND,
        None,
    )


def test_error_result_prefers_terminal_reason_over_placeholder_success_subtype(
    tmp_path: Path,
) -> None:
    events = tmp_path / "events.jsonl"
    events.write_text(_stream(), encoding="utf-8")

    cause = _extract_terminating_cause(events, events)

    assert cause["is_error"] is True
    assert cause["subtype"] == "success"
    assert cause["terminal_reason"] == "api_error"
    assert cause["cause"] == "result_error:api_error"


def test_review_session_summary_classifies_auth_failure_as_launch_failure(
    tmp_path: Path,
) -> None:
    events = tmp_path / "issue-100-review.events.jsonl"
    log = tmp_path / "issue-100-review.claude.log"
    events.write_text(_stream(), encoding="utf-8")
    log.write_text(_stream(), encoding="utf-8")

    outcome = _extract_review_session_summary(
        events,
        log,
        max_turns=20,
        harness_auth_evidence=claude_harness_auth_evidence,
    )

    assert outcome is not None
    assert outcome.reason == "launch_failed"
    assert outcome.did_substantial_work is False
    assert outcome.turn_count == 1
    assert outcome.tool_call_count == 0
    assert outcome.terminating_cause["cause"] == "result_error:api_error"
    assert outcome.harness_auth_evidence is not None


class _SweepEnv:
    def __init__(self, tmp_path: Path) -> None:
        self.repo_root = tmp_path / "repo"
        _init_git_repo(self.repo_root)
        self.reviews_dir = tmp_path / "reviews"
        self.reviews_dir.mkdir()
        self.config = OrchestratorConfig(review_dispatch=ReviewDispatchConfig(enabled=True))
        self.state_file = tmp_path / "state.json"
        self.state_file.write_text(
            json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}), encoding="utf-8"
        )
        self.started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")

    def plant(self, pr: int = 100) -> Path:
        with state_lock(self.state_file):
            state = load_state(self.state_file)
            prior = state["prs"].get(str(pr), {})
            state["prs"][str(pr)] = {
                **prior,
                "number": pr,
                "issue_number": 10,
                "review_dispatch_status": "review_dispatch_dispatched",
                "review_dispatched_at": self.started,
                "reviewer_pid": 999999999,
                "reviewer_process_start_time": 1.0,
                "review_dispatch_attempt_count": int(prior.get("review_dispatch_attempt_count", 0))
                + 1,
            }
            save_state(self.state_file, state)
        log_path = self.reviews_dir / f"issue-{pr}-review.claude.log"
        log_path.write_text(_stream(), encoding="utf-8")
        sidecar = {
            "issue_number": pr,
            "branch": "agent/issue-10-fix",
            "worktree_path": str(self.repo_root / "wt"),
            "prompt_path": str(self.repo_root / "prompt.md"),
            "command": ["claude", "-p"],
            "pid": 999999999,
            "started_at": self.started,
            "log_path": str(log_path),
            "error": None,
            "process_start_time": 1.0,
        }
        sidecar_path = self.reviews_dir / f"issue-{pr}.claude.json"
        sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
        role_quota_ledger.stamp_session(
            sidecar_path,
            role_quota_ledger.session_stamp("reviewer", CLAUDE.harness, CLAUDE.model, 0),
        )
        return sidecar_path

    def sweep(self) -> dict[str, Any]:
        _detect_and_handle_stalled_reviews(
            self.reviews_dir,
            self.state_file,
            self.config,
            self.repo_root,
            write_gate=WriteGate(dry_run=False, state_path=self.state_file, repo="repo"),
        )
        return load_state(self.state_file)


def test_stalled_reviewer_auth_death_rolls_back_and_blocks_claude_code(tmp_path: Path) -> None:
    env = _SweepEnv(tmp_path)
    env.plant()

    state = env.sweep()

    pr = state["prs"]["100"]
    assert pr["review_dispatch_status"] is None
    assert pr["review_dispatch_attempt_count"] == 0
    block = role_quota_ledger.read_harness_block("claude-code")
    assert block is not None
    assert block.episode_open
    assert "authentication_failed" in block.evidence
    assert block.until > datetime.now(UTC)
    stalled = [e for e in state["events"] if e["kind"] == "review_dispatch_stalled"]
    assert stalled[-1]["payload"]["reason"] == "harness_auth_failed"
    assert stalled[-1]["payload"]["harness"] == "claude-code"


def test_three_auth_misses_never_count_or_escalate(tmp_path: Path) -> None:
    env = _SweepEnv(tmp_path)
    for _ in range(3):
        env.plant()
        state = env.sweep()
        pr = state["prs"]["100"]
        assert pr["review_dispatch_attempt_count"] == 0
        assert pr.get("status") != "escalated"

    assert not [e for e in state["events"] if e["kind"] == "review_dispatch_escalated"]


def _app_with_chain(tmp_path: Path) -> OrchestratorApp:
    config = OrchestratorConfig(
        reviewer=ReviewerRoleConfig(
            harness=CLAUDE.harness,
            model=CLAUDE.model,
            fallbacks=(DEVIN_FALLBACK,),
        ),
        review_dispatch=ReviewDispatchConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.root.mkdir(parents=True, exist_ok=True)
    paths.state_file.write_text(
        json.dumps({"version": 1, "issues": {}, "prs": {}, "events": []}), encoding="utf-8"
    )
    pr = {
        "number": 100,
        "title": "Fix #10",
        "url": "https://example.test/pull/100",
        "headRefName": "agent/issue-10-fix",
        "baseRefName": "main",
        "headRefOid": "sha-100",
        "mergeStateStatus": "CLEAN",
        "body": "Closes #10",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
    }
    fake_gh = FakeGitHub()
    fake_gh.issues = []
    fake_gh.prs = [pr]
    _write_review_packet(tmp_path, 100, "sha-100")
    return OrchestratorApp(tmp_path, paths, config, fake_gh)


def test_next_reviewer_selection_skips_claude_and_names_harness_auth(
    tmp_path: Path, monkeypatch
) -> None:
    app = _app_with_chain(tmp_path / "repo")
    calls: list[dict[str, Any]] = []

    def launch(harness: str, kwargs: dict[str, Any]) -> Any:
        calls.append({"harness": harness, **kwargs})
        pr = kwargs["pr_number"]
        sidecar = role_quota_ledger.sidecar_path_for(kwargs["reviews_dir"], harness, pr)
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        sidecar.write_text(json.dumps({"issue_number": pr, "pid": 12345}), encoding="utf-8")
        return _fake_claude_worker_record(pr, kwargs["branch"])

    from charlie_work import host as host_pkg
    from charlie_work.host.fakes import FakeReviewLauncher

    monkeypatch.setattr(
        host_pkg,
        "_ACTIVE",
        dataclasses.replace(host_pkg.current(), launch=FakeReviewLauncher([launch])),
    )
    monkeypatch.setattr(app, "_comment_pr", lambda *args, **kwargs: None)

    started = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    reviews_dir = app._layout.reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)
    _make_dead_review_sidecar(reviews_dir, 100, _stream(), started_at=started)
    (reviews_dir / "issue-100-review.events.jsonl").write_text(_stream(), encoding="utf-8")
    sidecar = reviews_dir / "issue-100.claude.json"
    role_quota_ledger.stamp_session(
        sidecar, role_quota_ledger.session_stamp("reviewer", CLAUDE.harness, CLAUDE.model, 0)
    )
    _set_review_dispatched_state(app, 100, 10, started)
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        state["prs"]["100"]["review_dispatch_attempt_count"] = 1
        save_state(app.paths.state_file, state)

    result = app.dispatch_reviews()

    assert result.ok, result.message
    assert [call["harness"] for call in calls] == [DEVIN_FALLBACK.harness]
    [missed] = query_events(app.paths.state_file, kind="review_verdict_missed")
    assert missed["payload"]["reason"] == "launch_failed"
    assert missed["payload"]["cause"]["cause"] == "result_error:api_error"
    assert missed["payload"]["harness_auth_evidence"] is not None
    [event] = query_events(app.paths.state_file, kind="role_fallback_selected")
    skipped = event["payload"]["skipped"]
    assert skipped[0]["harness"] == CLAUDE.harness
    assert skipped[0]["harness_auth"] is True
    assert event["payload"]["harness"] == DEVIN_FALLBACK.harness


def test_real_multi_turn_death_is_still_counted(tmp_path: Path) -> None:
    env = _SweepEnv(tmp_path)
    real_assistant = json.dumps(
        {
            "type": "assistant",
            "message": {
                "model": "claude-sonnet-5-5",
                "content": [
                    {"type": "text", "text": "Inspecting the diff."},
                    {"type": "tool_use", "name": "Bash", "input": {"command": "git diff"}},
                ],
                "usage": {"input_tokens": 100, "output_tokens": 30},
            },
        }
    )
    synthetic = _stream().splitlines()[0]
    terminal = json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": True,
            "terminal_reason": "api_error",
            "api_error_status": None,
            "num_turns": 3,
        }
    )
    env.plant()
    (env.reviews_dir / "issue-100-review.claude.log").write_text(
        "\n".join([real_assistant, real_assistant, synthetic, terminal]), encoding="utf-8"
    )

    state = env.sweep()

    pr = state["prs"]["100"]
    assert pr["review_dispatch_status"] == "review_dispatch_failed"
    assert pr["review_dispatch_attempt_count"] == 1
    assert role_quota_ledger.read_harness_block("claude-code") is None
