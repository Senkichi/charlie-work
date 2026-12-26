from __future__ import annotations

from pathlib import Path
from _fleet_dispatch_fixtures import (
    _patch_ci_fleet_dirty_for_hermetic_tests as _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests as _patch_self_deploy_for_fleet_tests,
    _repair_payload,
)
from charlie_work.fleet_dispatch import (
    _build_fleet_attention_digest,
    _extract_attention_events,
)
from charlie_work.command_result import CommandResult


def test_build_fleet_attention_digest_maps_escalated_label_repair_error() -> None:
    result = CommandResult(
        True,
        "review dispatch disabled",
        {"escalated_labels_repaired": _repair_payload(errored=[901])},
    )
    events = _extract_attention_events("owner/repo", result)

    digest = _build_fleet_attention_digest(events)

    repair_entries = [e for e in digest.transitions if e.issue_number == 901]
    assert len(repair_entries) == 1
    entry = repair_entries[0]
    assert entry.health == "ERROR"
    assert entry.adapter_kind == "owner/repo"
    assert "901" in (entry.last_log_line or "")


def test_build_fleet_attention_digest_maps_review_verdict_events() -> None:
    events = [
        {
            "repo_key": "owner/repo1",
            "type": "review_verdict_recorded",
            "issue_number": 10,
            "pr": 100,
            "decision": "approved",
        },
        {
            "repo_key": "owner/repo1",
            "type": "review_verdict_missed",
            "issue_number": 11,
            "pr": 101,
            "reason": "no parseable verdict",
        },
    ]

    digest = _build_fleet_attention_digest(events)

    by_health = {e.health: e for e in digest.transitions}
    assert by_health["OK"].last_log_line == "approved recorded for PR 100"
    assert by_health["OK"].issue_number == 10
    assert by_health["ERROR"].last_log_line == "no parseable verdict"
    assert by_health["ERROR"].issue_number == 11


def test_build_fleet_attention_digest_observed_repo_keys_reconciles_stale_error(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import (
        _build_fleet_attention_digest,
        _fleet_health_state_path,
        _load_fleet_health_state,
    )

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    events = [
        {
            "repo_key": "owner/repo",
            "type": "error",
            "issue_number": 100,
            "error": "PR #100 review failed: timeout",
        }
    ]
    digest1 = _build_fleet_attention_digest(events, state_file=state_file)
    assert len(digest1.transitions) == 1
    assert _load_fleet_health_state(state_file) == {"owner/repo:100": "ERROR"}

    digest2 = _build_fleet_attention_digest(
        [], state_file=state_file, observed_repo_keys=frozenset({"owner/repo"})
    )
    assert digest2.transitions == ()
    assert _load_fleet_health_state(state_file) == {}


def test_build_fleet_attention_digest_stateful_keeps_review_verdict_heartbeat(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import _build_fleet_attention_digest, _fleet_health_state_path

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    events = [
        {
            "repo_key": "owner/repo1",
            "type": "review_verdict_recorded",
            "issue_number": 10,
            "pr": 100,
            "decision": "approved",
        }
    ]

    digest1 = _build_fleet_attention_digest(events, state_file=state_file)
    assert len(digest1.transitions) == 1
    assert digest1.transitions[0].health == "OK"
    assert digest1.transitions[0].last_log_line == "approved recorded for PR 100"

    digest2 = _build_fleet_attention_digest(events, state_file=state_file)
    assert len(digest2.transitions) == 1
    assert digest2.transitions[0].health == "OK"


def test_build_fleet_attention_digest_stateful_keeps_review_verdict_missed_every_pass(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import _build_fleet_attention_digest, _fleet_health_state_path

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    events = [
        {
            "repo_key": "owner/repo1",
            "type": "review_verdict_missed",
            "issue_number": 11,
            "pr": 101,
            "reason": "no parseable verdict",
        }
    ]

    digest1 = _build_fleet_attention_digest(events, state_file=state_file)
    assert len(digest1.transitions) == 1
    assert digest1.transitions[0].health == "ERROR"
    assert digest1.transitions[0].last_log_line == "no parseable verdict"

    digest2 = _build_fleet_attention_digest(events, state_file=state_file)
    assert len(digest2.transitions) == 1
    assert digest2.transitions[0].health == "ERROR"


def test_build_fleet_attention_digest_stateful_mixed_persistent_and_occurrence(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import _build_fleet_attention_digest, _fleet_health_state_path

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    persistent_event = {
        "repo_key": "owner/repo",
        "type": "error",
        "issue_number": 42,
        "error": "launch failed: OSError",
    }
    occurrence_event = {
        "repo_key": "owner/repo",
        "type": "review_verdict_recorded",
        "issue_number": 42,
        "pr": 420,
        "decision": "approved",
    }

    digest1 = _build_fleet_attention_digest(
        [persistent_event, occurrence_event], state_file=state_file
    )
    healths = [t.health for t in digest1.transitions]
    assert healths == ["ERROR", "OK"]

    digest2 = _build_fleet_attention_digest(
        [persistent_event, occurrence_event], state_file=state_file
    )
    assert [t.health for t in digest2.transitions] == ["OK"]

    stalled_event = {
        "repo_key": "owner/repo",
        "type": "stalled",
        "issue_number": 42,
        "reason": "no progress for 30m",
    }
    digest3 = _build_fleet_attention_digest(
        [stalled_event, occurrence_event], state_file=state_file
    )
    healths3 = [t.health for t in digest3.transitions]
    assert healths3 == ["STALLED", "OK"]
    assert digest3.transitions[0].previous_health == "ERROR"


def test_build_fleet_attention_digest_stateful_skips_repeats(tmp_path: Path) -> None:
    from charlie_work.fleet_dispatch import _build_fleet_attention_digest, _fleet_health_state_path

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    events = [
        {
            "repo_key": "owner/repo",
            "type": "error",
            "issue_number": 100,
            "error": "PR #100 review failed: timeout",
        }
    ]

    digest1 = _build_fleet_attention_digest(events, state_file=state_file)
    assert len(digest1.transitions) == 1
    assert digest1.transitions[0].health == "ERROR"
    assert digest1.transitions[0].previous_health is None

    digest2 = _build_fleet_attention_digest(events, state_file=state_file)
    assert digest2.transitions == ()


def test_filter_fleet_health_transitions_dedups_repeated_error(tmp_path: Path) -> None:
    from dataclasses import replace

    from charlie_work.fleet_dispatch import (
        _fleet_health_state_path,
        _filter_fleet_health_transitions,
    )
    from charlie_work.notify import AttentionEntry

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    entry = AttentionEntry(
        issue_number=42,
        adapter_kind="owner/repo",
        health="ERROR",
        previous_health=None,
        last_log_line="failed to launch claude: OSError",
        pid=None,
    )

    first = _filter_fleet_health_transitions([entry], state_file)
    assert len(first) == 1
    assert first[0].health == "ERROR"
    assert first[0].previous_health is None

    second = _filter_fleet_health_transitions([entry], state_file)
    assert second == []

    stalled = replace(entry, health="STALLED")
    third = _filter_fleet_health_transitions([stalled], state_file)
    assert len(third) == 1
    assert third[0].health == "STALLED"
    assert third[0].previous_health == "ERROR"


def test_filter_fleet_health_transitions_leaves_unobserved_repo_keys_untouched(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import (
        _fleet_health_state_path,
        _filter_fleet_health_transitions,
        _load_fleet_health_state,
    )
    from charlie_work.notify import AttentionEntry

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    entry = AttentionEntry(
        issue_number=7,
        adapter_kind="owner/skipped-repo",
        health="ERROR",
        previous_health=None,
        last_log_line="stalled",
        pid=None,
    )
    first = _filter_fleet_health_transitions([entry], state_file)
    assert len(first) == 1

    second = _filter_fleet_health_transitions(
        [], state_file, observed_repo_keys=frozenset({"owner/other-repo"})
    )
    assert second == []
    assert _load_fleet_health_state(state_file) == {"owner/skipped-repo:7": "ERROR"}


def test_filter_fleet_health_transitions_reconciles_stale_key_when_repo_observed(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import (
        _fleet_health_state_path,
        _filter_fleet_health_transitions,
        _load_fleet_health_state,
    )
    from charlie_work.notify import AttentionEntry

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    entry = AttentionEntry(
        issue_number=42,
        adapter_kind="owner/repo",
        health="ERROR",
        previous_health=None,
        last_log_line="failed to launch claude: OSError",
        pid=None,
    )

    first = _filter_fleet_health_transitions([entry], state_file)
    assert len(first) == 1
    assert _load_fleet_health_state(state_file) == {"owner/repo:42": "ERROR"}

    second = _filter_fleet_health_transitions(
        [], state_file, observed_repo_keys=frozenset({"owner/repo"})
    )
    assert second == []
    assert _load_fleet_health_state(state_file) == {}

    third = _filter_fleet_health_transitions([entry], state_file)
    assert len(third) == 1
    assert third[0].previous_health is None


def test_filter_fleet_health_transitions_self_deploy_key_survives_repo_reconciliation(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import (
        _fleet_health_state_path,
        _filter_fleet_health_transitions,
        _load_fleet_health_state,
    )
    from charlie_work.notify import AttentionEntry

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    self_deploy_entry = AttentionEntry(
        issue_number=-1,
        adapter_kind="self-deploy",
        health="ERROR",
        previous_health=None,
        last_log_line="pull failed",
        pid=None,
    )
    _filter_fleet_health_transitions([self_deploy_entry], state_file)
    assert _load_fleet_health_state(state_file) == {"self-deploy:-1": "ERROR"}

    result = _filter_fleet_health_transitions(
        [], state_file, observed_repo_keys=frozenset({"owner/repo"})
    )
    assert result == []
    assert _load_fleet_health_state(state_file) == {"self-deploy:-1": "ERROR"}


def test_filter_fleet_health_transitions_drops_key_for_unregistered_repo(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import (
        _fleet_health_state_path,
        _filter_fleet_health_transitions,
        _load_fleet_health_state,
    )
    from charlie_work.notify import AttentionEntry

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    entries = [
        AttentionEntry(
            issue_number=-1,
            adapter_kind="owner/removed-repo",
            health="ERROR",
            previous_health=None,
            last_log_line="lane error",
            pid=None,
        ),
        AttentionEntry(
            issue_number=7,
            adapter_kind="owner/registered-repo",
            health="ERROR",
            previous_health=None,
            last_log_line="stalled",
            pid=None,
        ),
        AttentionEntry(
            issue_number=-1,
            adapter_kind="self-deploy",
            health="ERROR",
            previous_health=None,
            last_log_line="pull failed",
            pid=None,
        ),
    ]
    _filter_fleet_health_transitions(entries, state_file)
    assert _load_fleet_health_state(state_file) == {
        "owner/removed-repo:-1": "ERROR",
        "owner/registered-repo:7": "ERROR",
        "self-deploy:-1": "ERROR",
    }

    result = _filter_fleet_health_transitions(
        [],
        state_file,
        observed_repo_keys=frozenset(),
        registered_repo_keys=frozenset({"owner/registered-repo"}),
    )
    assert result == []
    assert _load_fleet_health_state(state_file) == {
        "owner/registered-repo:7": "ERROR",
        "self-deploy:-1": "ERROR",
    }


def test_build_fleet_attention_digest_forwards_registered_repo_keys(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import (
        _build_fleet_attention_digest,
        _fleet_health_state_path,
        _load_fleet_health_state,
    )

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    events = [
        {
            "repo_key": "owner/ghost",
            "type": "error",
            "issue_number": -1,
            "error": "lane error from a repo later removed from the registry",
        }
    ]
    digest1 = _build_fleet_attention_digest(events, state_file=state_file)
    assert len(digest1.transitions) == 1
    assert _load_fleet_health_state(state_file) == {"owner/ghost:-1": "ERROR"}

    digest2 = _build_fleet_attention_digest(
        [],
        state_file=state_file,
        observed_repo_keys=frozenset({"owner/repo"}),
        registered_repo_keys=frozenset({"owner/repo"}),
    )
    assert digest2.transitions == ()
    assert _load_fleet_health_state(state_file) == {}


def test_filter_fleet_health_transitions_none_registered_keys_disables_membership_gc(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import (
        _fleet_health_state_path,
        _filter_fleet_health_transitions,
        _load_fleet_health_state,
    )
    from charlie_work.notify import AttentionEntry

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    entries = [
        AttentionEntry(
            issue_number=-1,
            adapter_kind="owner/ghost",
            health="ERROR",
            previous_health=None,
            last_log_line="lane error",
            pid=None,
        ),
        AttentionEntry(
            issue_number=5,
            adapter_kind="owner/repo",
            health="ERROR",
            previous_health=None,
            last_log_line="stalled",
            pid=None,
        ),
        AttentionEntry(
            issue_number=-1,
            adapter_kind="self-deploy",
            health="ERROR",
            previous_health=None,
            last_log_line="pull failed",
            pid=None,
        ),
    ]
    _filter_fleet_health_transitions(entries, state_file)
    assert _load_fleet_health_state(state_file) == {
        "owner/ghost:-1": "ERROR",
        "owner/repo:5": "ERROR",
        "self-deploy:-1": "ERROR",
    }

    result = _filter_fleet_health_transitions(
        [],
        state_file,
        observed_repo_keys=frozenset({"owner/repo"}),
        registered_repo_keys=None,
    )
    assert result == []
    assert _load_fleet_health_state(state_file) == {
        "owner/ghost:-1": "ERROR",
        "self-deploy:-1": "ERROR",
    }


def test_filter_fleet_health_transitions_empty_registered_keys_disables_membership_gc(
    tmp_path: Path,
) -> None:
    from charlie_work.fleet_dispatch import (
        _fleet_health_state_path,
        _filter_fleet_health_transitions,
        _load_fleet_health_state,
    )
    from charlie_work.notify import AttentionEntry

    state_file = _fleet_health_state_path(str(tmp_path / "fleet"))
    entries = [
        AttentionEntry(
            issue_number=-1,
            adapter_kind="owner/ghost",
            health="ERROR",
            previous_health=None,
            last_log_line="lane error",
            pid=None,
        ),
    ]
    _filter_fleet_health_transitions(entries, state_file)
    assert _load_fleet_health_state(state_file) == {"owner/ghost:-1": "ERROR"}

    result = _filter_fleet_health_transitions(
        [],
        state_file,
        observed_repo_keys=frozenset(),
        registered_repo_keys=frozenset(),
    )
    assert result == []
    assert _load_fleet_health_state(state_file) == {"owner/ghost:-1": "ERROR"}


def test_reconcile_fleet_health_baselines_pure_contract() -> None:
    from charlie_work.fleet_dispatch import reconcile_fleet_health_baselines

    new_baselines, dropped = reconcile_fleet_health_baselines(
        {
            "owner/ghost:-1": "ERROR",
            "owner/repo:5": "ERROR",
            "owner/registered:7": "ERROR",
            "self-deploy:-1": "OK",
        },
        touched_keys=frozenset({"owner/registered:7"}),
        observed_repo_keys=frozenset({"owner/repo"}),
        registered_repo_keys=frozenset({"owner/registered"}),
    )
    assert new_baselines == {
        "owner/registered:7": "ERROR",
        "self-deploy:-1": "OK",
    }
    assert dropped == ["owner/ghost:-1"]


def test_digest_renders_event_types_that_have_no_explicit_branch() -> None:
    events = [
        {"repo_key": "fleet", "type": "runner_allocation_error", "error": "managed_root missing"},
        {
            "repo_key": "fleet",
            "type": "runner_allocation_skipped",
            "reason": "no usable repo root",
        },
    ]

    digest = _build_fleet_attention_digest(events)

    assert len(digest.transitions) == 2
    rendered = {entry.health: entry.last_log_line for entry in digest.transitions}
    assert rendered["ERROR"] == "managed_root missing"
    assert rendered["INFO"] == "no usable repo root"


def test_digest_stays_quiet_on_a_converged_allocation_pass() -> None:
    from charlie_work.fleet_dispatch import _build_fleet_attention_digest

    converged = [
        {
            "repo_key": "fleet",
            "type": "runner_allocation",
            "started": 0,
            "parked": 0,
            "budget": 8,
            "notes": ["Senkichi/job-cannon: holding 4 surplus slot(s) - slack for 0/3 pass(es)"],
            "dry_run": False,
        }
    ]
    digest = _build_fleet_attention_digest(converged)
    assert digest.transitions == ()


def test_digest_still_surfaces_allocation_failures() -> None:
    from charlie_work.fleet_dispatch import _build_fleet_attention_digest

    failures = [
        {"repo_key": "fleet", "type": "runner_allocation_error", "error": "managed_root missing"},
        {
            "repo_key": "fleet",
            "type": "runner_allocation_slot_error",
            "runner": "cw-2",
            "action": "park",
            "message": "still busy",
        },
        {"repo_key": "fleet", "type": "runner_allocation_skipped", "reason": "no registry anchor"},
    ]
    digest = _build_fleet_attention_digest(failures)
    assert len(digest.transitions) == 3
    healths = {e.health for e in digest.transitions}
    assert "ERROR" in healths
    reasons = " ".join(str(e.last_log_line) for e in digest.transitions)
    assert "managed_root missing" in reasons
    assert "no registry anchor" in reasons
