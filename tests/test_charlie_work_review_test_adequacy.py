from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from _review_fixtures import _test_adequacy_app
from charlie_work.state import load_state, save_state
from _dispatch_fixtures import _stub_real_activity_probe_for_stalled_tests  # noqa: F401


def test_review_test_adequacy_disabled_is_noop(tmp_path: Path, monkeypatch) -> None:
    app = _test_adequacy_app(tmp_path, enabled=False)
    calls = {"n": 0}

    def _fake_check(diff, pr, config, commit_messages=()):
        calls["n"] += 1
        raise AssertionError("check_test_adequacy should not be called when disabled")

    monkeypatch.setattr("charlie_work.workflow.check_test_adequacy", _fake_check)

    result = app.review(456)

    assert calls["n"] == 0
    assert result.ok is True
    assert "prompt_path" in result.data


def test_review_test_adequacy_hard_fail_records_request_changes(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.janitor import TestAdequacyFacts, TestAdequacyVerdict
    from charlie_work.command_result import CommandResult

    app = _test_adequacy_app(tmp_path, enabled=True)
    calls = {"check_test_adequacy": 0, "record_review": 0, "transition": 0}

    hard_fail_verdict = TestAdequacyVerdict(
        ok=False,
        failures=("Product code changed (15 LOC added) but no test files changed.",),
        warnings=(),
        facts=TestAdequacyFacts(
            added_product_loc=15,
            added_test_loc=0,
            assertion_count=0,
            test_files_changed=0,
            untested_product_files=("src/foo.py", "src/bar.py"),
            exempt=False,
            exempt_reason="",
        ),
    )

    def _fake_check(diff, pr, config, commit_messages=()):
        calls["check_test_adequacy"] += 1
        return hard_fail_verdict

    def _fake_record_review(pr_number, decision, **kwargs):
        calls["record_review"] += 1
        assert decision == "request_changes"
        summary = kwargs.get("summary", "")
        assert "Test adequacy check failed" in summary
        assert "src/foo.py" in summary
        assert "src/bar.py" in summary
        assert "Test-exempt:" in summary
        return CommandResult(True, "record_review called", {})

    def _fake_transition(gh, labels, issue_number, edge, **_kwargs):
        calls["transition"] += 1
        assert edge == "review_started"
        from charlie_work.labels import TransitionResult, TransitionOutcome

        return TransitionResult(
            outcome=TransitionOutcome.APPLIED,
            add_failures=[],
            remove_failures=[],
        )

    monkeypatch.setattr("charlie_work.workflow.check_test_adequacy", _fake_check)
    monkeypatch.setattr("charlie_work.workflow.transition", _fake_transition)
    monkeypatch.setattr(app, "record_review", _fake_record_review)

    result = app.review(456)

    assert calls["check_test_adequacy"] == 1
    assert calls["transition"] == 1
    assert calls["record_review"] == 1
    assert result.ok is True
    assert result.data == {}


def test_review_test_adequacy_hard_fail_label_set(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.janitor import TestAdequacyFacts, TestAdequacyVerdict
    from charlie_work.labels import TransitionResult, TransitionOutcome
    from charlie_work.command_result import CommandResult

    app = _test_adequacy_app(tmp_path, enabled=True)
    transition_calls = []

    hard_fail_verdict = TestAdequacyVerdict(
        ok=False,
        failures=("Product code changed (15 LOC added) but no test files changed.",),
        warnings=(),
        facts=TestAdequacyFacts(
            added_product_loc=15,
            added_test_loc=0,
            assertion_count=0,
            test_files_changed=0,
            untested_product_files=("src/foo.py",),
            exempt=False,
            exempt_reason="",
        ),
    )

    def _fake_check(diff, pr, config, commit_messages=()):
        return hard_fail_verdict

    def _fake_record_review(pr_number, decision, **kwargs):
        transition_calls.append("rework_requested")
        return CommandResult(True, "record_review called", {})

    def _fake_transition(gh, labels, issue_number, edge, **_kwargs):
        transition_calls.append(edge)
        if edge == "review_started":
            return TransitionResult(
                outcome=TransitionOutcome.APPLIED,
                add_failures=[],
                remove_failures=[],
            )
        elif edge == "rework_requested":
            return TransitionResult(
                outcome=TransitionOutcome.APPLIED,
                add_failures=[],
                remove_failures=[],
            )
        raise AssertionError(f"Unexpected transition: {edge}")

    monkeypatch.setattr("charlie_work.workflow.check_test_adequacy", _fake_check)
    monkeypatch.setattr("charlie_work.workflow.transition", _fake_transition)
    monkeypatch.setattr(app, "record_review", _fake_record_review)

    app.review(456)

    assert transition_calls == ["review_started", "rework_requested"]


def test_review_test_adequacy_unchanged_head_not_rerecorded(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.janitor import TestAdequacyFacts, TestAdequacyVerdict
    from charlie_work.command_result import CommandResult

    app = _test_adequacy_app(tmp_path, enabled=True)
    check_calls = {"n": 0}

    hard_fail_verdict = TestAdequacyVerdict(
        ok=False,
        failures=("Product code changed (15 LOC added) but no test files changed.",),
        warnings=(),
        facts=TestAdequacyFacts(
            added_product_loc=15,
            added_test_loc=0,
            assertion_count=0,
            test_files_changed=0,
            untested_product_files=("src/foo.py",),
            exempt=False,
            exempt_reason="",
        ),
    )

    def _fake_check(diff, pr, config, commit_messages=()):
        check_calls["n"] += 1
        return hard_fail_verdict

    def _fake_record_review(pr_number, decision, **kwargs):
        return CommandResult(True, "record_review called", {})

    def _fake_transition(gh, labels, issue_number, edge, **_kwargs):
        from charlie_work.labels import TransitionResult, TransitionOutcome

        return TransitionResult(
            outcome=TransitionOutcome.APPLIED,
            add_failures=[],
            remove_failures=[],
        )

    monkeypatch.setattr("charlie_work.workflow.check_test_adequacy", _fake_check)
    monkeypatch.setattr("charlie_work.workflow.transition", _fake_transition)
    monkeypatch.setattr(app, "record_review", _fake_record_review)

    app.gh.pr_head_shas[456] = "abc123abcdefabcdefabcdefabcdefabcdefabcd"
    result1 = app.review(456)
    assert check_calls["n"] == 1
    assert result1.ok is True

    state = load_state(app.paths.state_file)
    if "456" not in state["prs"]:
        state["prs"]["456"] = {}
    state["prs"]["456"]["decision"] = "request_changes"
    state["prs"]["456"]["reviewed_head_sha"] = "abc123abcdefabcdefabcdefabcdefabcdefabcd"
    state["issues"]["123"] = {
        **state["issues"].get("123", {}),
        "number": 123,
        "status": "rework_requested",
    }
    save_state(app.paths.state_file, state)

    pr_decision_dir = app.paths.prs / "pr-456"
    pr_decision_dir.mkdir(parents=True, exist_ok=True)
    (pr_decision_dir / "review-decision.json").write_text(
        json.dumps(
            {
                "decision": "request_changes",
                "reviewed_head_sha": "abc123abcdefabcdefabcdefabcdefabcdefabcd",
            }
        ),
        encoding="utf-8",
    )

    result2 = app.review(456)
    assert check_calls["n"] == 1
    assert result2.ok is False
    assert "janitor gate blocked" in result2.message
    assert "unchanged since request_changes" in result2.message


def test_review_test_adequacy_escalates_at_max_rework_cycles(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.janitor import TestAdequacyFacts, TestAdequacyVerdict
    from charlie_work.command_result import CommandResult

    app = _test_adequacy_app(tmp_path, enabled=True, max_rework_cycles=2)
    check_calls = {"n": 0}

    hard_fail_verdict = TestAdequacyVerdict(
        ok=False,
        failures=("Product code changed (15 LOC added) but no test files changed.",),
        warnings=(),
        facts=TestAdequacyFacts(
            added_product_loc=15,
            added_test_loc=0,
            assertion_count=0,
            test_files_changed=0,
            untested_product_files=("src/foo.py",),
            exempt=False,
            exempt_reason="",
        ),
    )

    def _fake_check(diff, pr, config, commit_messages=()):
        check_calls["n"] += 1
        return hard_fail_verdict

    def _fake_record_review(pr_number, decision, **kwargs):
        state = load_state(app.paths.state_file)
        pr_state = state["prs"].get(str(pr_number), {})
        request_changes_count = int(pr_state.get("request_changes_count", 0))
        if decision == "request_changes":
            escalated = request_changes_count >= 2
            reviewed_head_sha = app.gh.pr_head_shas.get(pr_number)
            head_advanced = reviewed_head_sha != pr_state.get("reviewed_head_sha")
            if not escalated and head_advanced:
                request_changes_count += 1
            pr_state["request_changes_count"] = request_changes_count
            state["prs"][str(pr_number)] = pr_state
            save_state(app.paths.state_file, state)
        else:
            escalated = False
        return CommandResult(True, "record_review called", {"escalated": escalated})

    def _fake_transition(gh, labels, issue_number, edge, **_kwargs):
        from charlie_work.labels import TransitionResult, TransitionOutcome

        return TransitionResult(
            outcome=TransitionOutcome.APPLIED,
            add_failures=[],
            remove_failures=[],
        )

    monkeypatch.setattr("charlie_work.workflow.check_test_adequacy", _fake_check)
    monkeypatch.setattr("charlie_work.workflow.transition", _fake_transition)
    monkeypatch.setattr(app, "record_review", _fake_record_review)

    app.gh.pr_head_shas[456] = "sha-1"
    result1 = app.review(456)
    assert result1.data["escalated"] is False

    app.gh.pr_head_shas[456] = "sha-2"
    result2 = app.review(456)
    assert result2.data["escalated"] is False

    app.gh.pr_head_shas[456] = "sha-3"
    result3 = app.review(456)
    assert result3.data["escalated"] is True


def test_review_test_adequacy_pass_proceeds_to_packet(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.janitor import TestAdequacyFacts, TestAdequacyVerdict

    app = _test_adequacy_app(tmp_path, enabled=True)
    check_calls = {"n": 0}

    pass_verdict = TestAdequacyVerdict(
        ok=True,
        failures=(),
        warnings=(),
        facts=TestAdequacyFacts(
            added_product_loc=15,
            added_test_loc=20,
            assertion_count=5,
            test_files_changed=2,
            untested_product_files=(),
            exempt=False,
            exempt_reason="",
        ),
    )

    def _fake_check(diff, pr, config, commit_messages=()):
        check_calls["n"] += 1
        return pass_verdict

    monkeypatch.setattr("charlie_work.workflow.check_test_adequacy", _fake_check)

    result = app.review(456)

    assert check_calls["n"] == 1
    assert result.ok is True


_NO_TEST_PRODUCT_DIFF = """diff --git a/src/feature.py b/src/feature.py
index 123..456 100644
--- a/src/feature.py
+++ b/src/feature.py
@@ -1,3 +1,5 @@
 def feature():
     pass
+def new_feature():
+    pass
"""


def test_review_test_adequacy_commit_trailer_exempts(tmp_path: Path, monkeypatch) -> None:
    from charlie_work.janitor import check_test_adequacy as real_check

    app = _test_adequacy_app(tmp_path, enabled=True, min_product_lines=1)
    app.gh.diffs[456] = _NO_TEST_PRODUCT_DIFF
    trailer_message = "fix: regenerate schema fixture\n\nTest-exempt: generated fixture"
    app.gh.pr_commits_by_number[456] = [
        {"sha": "bad0", "commit": None},
        {"sha": "abc1", "commit": {"message": trailer_message}},
    ]

    captured: dict[str, list[str]] = {}

    def _spy(diff, pr, config, commit_messages=()):
        captured["commit_messages"] = list(commit_messages)
        return real_check(diff, pr, config, commit_messages)

    monkeypatch.setattr("charlie_work.workflow.check_test_adequacy", _spy)

    result = app.review(456)

    assert captured["commit_messages"] == ["", trailer_message]
    assert result.ok is True
    assert "prompt_path" in result.data
    packet = Path(result.data["prompt_path"]).read_text(encoding="utf-8")
    assert 'Test-exempt claim: "generated fixture"' in packet


def test_review_test_adequacy_pr_commits_none_falls_back_to_body(
    tmp_path: Path, monkeypatch
) -> None:
    from charlie_work.janitor import check_test_adequacy as real_check
    from charlie_work.command_result import CommandResult

    app = _test_adequacy_app(tmp_path, enabled=True, min_product_lines=1)
    app.gh.diffs[456] = _NO_TEST_PRODUCT_DIFF

    pr_commits_calls: list[int] = []

    def _pr_commits_none(number):
        pr_commits_calls.append(number)
        return None

    app.gh.pr_commits = _pr_commits_none

    captured: dict[str, Any] = {}

    def _spy(diff, pr, config, commit_messages=()):
        captured["commit_messages"] = list(commit_messages)
        return real_check(diff, pr, config, commit_messages)

    def _fake_record_review(pr_number, decision, **kwargs):
        captured["decision"] = decision
        captured["verdict_provenance"] = kwargs.get("verdict_provenance")
        return CommandResult(True, "record_review called", {})

    def _fake_transition(gh, labels, issue_number, edge, **_kwargs):
        from charlie_work.labels import TransitionResult, TransitionOutcome

        return TransitionResult(
            outcome=TransitionOutcome.APPLIED,
            add_failures=[],
            remove_failures=[],
        )

    monkeypatch.setattr("charlie_work.workflow.check_test_adequacy", _spy)
    monkeypatch.setattr("charlie_work.workflow.transition", _fake_transition)
    monkeypatch.setattr(app, "record_review", _fake_record_review)

    result = app.review(456)

    assert pr_commits_calls == [456]
    assert captured["commit_messages"] == []
    assert captured["decision"] == "request_changes"
    assert captured["verdict_provenance"] == "test_adequacy_auto_reject"
    assert result.ok is True
