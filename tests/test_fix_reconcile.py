"""Tests for TASK W3: generalized pr_open self-heal + issue/PR status normalization.

Covers the confirmed drift class where an issue carries NO active agent label
at all (bare ``automated-ready``) while an open PR already links to it -- the
original ``issue_active_label_with_open_pr`` gate only fired when a *wrong*
active label was present (``stale_active`` truthy), so an issue with zero
active labels was invisible to the self-heal even though it needed the same
repair. Also covers the new issue/PR status-normalization sweep that recovers
records whose ``status`` is missing or holds a value no code path in the
orchestrator ever assigns (e.g. ``"ready"``, which is only ever a label
default, never a status).

Reuses the lightweight ``FakeGitHub``/``_pr``/``_issue`` fixtures already
defined in ``test_reconcile.py`` (pytest's rootless import mode makes this a
plain top-level import, same pattern ``test_reconcile.py`` itself uses for
``_sessions_db_fixtures``).
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from charlie_work.config import AutoMergeConfig, OrchestratorConfig
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import resolved_layout, runtime_paths
from charlie_work.reconcile import (
    apply_fixes,
    detect_aviator_stale_blocked,
    detect_drift,
    detect_mergequeue_not_approved,
    detect_mergequeue_wedged,
)
from charlie_work.state import (
    ORCHESTRATOR_OWNED_ISSUE_STATUSES,
    PASSIVE_OPEN_STATUS,
    empty_state,
    load_state,
    save_state,
)
from charlie_work.workflow import _detect_and_handle_stalled_reviews
from charlie_work.write_gate import WriteGate

from _reconcile_fixtures import FakeGitHub, _issue, _pr, _write_local_issue


# Issue #1264 (W6 PR2): the WriteGate must carry THIS test's own state_file
# as state_path -- WriteGate.save_state() writes to self.state_path, not to
# whatever path the converted function was also given.
def _wg(state_file: Path, *, dry_run: bool = False) -> WriteGate:
    return WriteGate(dry_run=dry_run, state_path=state_file, repo="charlie-work")


def test_orphan_no_active_label_with_open_pr_is_drift() -> None:
    """A bare 'automated-ready' label + an open tracked PR is the orphan shape
    the original `stale_active` gate missed (empty set is falsy).
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "ready"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    # Exactly one drift item for issue 40 this pass -- the label/status repair
    # must not also double-fire the separate status-normalization sweep for
    # the same issue in the same pass.
    assert len(issue_40_items) == 1
    item = issue_40_items[0]
    assert item.kind == "issue_active_label_with_open_pr"
    assert item.pr_number == 50
    assert item.remove_labels == ()
    assert item.add_labels == (config.labels.pr_open,)
    assert item.new_status == PASSIVE_OPEN_STATUS


def test_orphan_no_active_label_with_open_pr_gets_label_and_status_repaired() -> None:
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "ready"}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "issue_active_label_with_open_pr"
    ]
    assert len(drift) == 1

    new_state = apply_fixes(gh, state, drift, config)

    assert (40, config.labels.pr_open) in gh.labels_added
    assert gh.labels_removed == []  # nothing to remove: no stale active label was present
    # PASSIVE_OPEN_STATUS -- not "ready" and not "approved" -- is the passive
    # status this self-heal writes once a PR is open and no verdict has
    # landed. Distinct from the active "reviewing" review() writes (#955).
    assert new_state["issues"]["40"]["status"] == PASSIVE_OPEN_STATUS


def test_corrupt_stub_status_normalized_on_closed_issue() -> None:
    """Issue #361: a record that is just {'merge_alert': 'OK'} (no status, no
    number) on an issue closed on GitHub must be normalized to 'closed'.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(361, [], state="CLOSED")])
    state = empty_state()
    state["issues"]["361"] = {"merge_alert": "OK"}

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "issue_status_normalized"
    ]
    assert len(drift) == 1
    assert drift[0].issue_number == 361
    assert drift[0].new_status == "closed"

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["issues"]["361"]["status"] == "closed"
    assert new_state["issues"]["361"]["merge_alert"] == "OK"  # other fields preserved


def test_closed_issue_with_invalid_status_gets_closed() -> None:
    """A record with an explicit but never-written status value (e.g. 'ready',
    which is only ever a label default, never a status) on a GH-closed issue
    is recomputed to 'closed', with unrelated cached fields preserved.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(374, [], state="CLOSED")])
    state = empty_state()
    state["issues"]["374"] = {
        "number": 374,
        "status": "ready",
        "title": "some cached title",
    }

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "issue_status_normalized"
    ]
    assert len(drift) == 1
    assert drift[0].new_status == "closed"

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["issues"]["374"]["status"] == "closed"
    assert new_state["issues"]["374"]["title"] == "some cached title"


def test_reopened_issue_with_closed_state_status_and_open_pr_is_rederived() -> None:
    """Issue #789 / AC-1 / AC-5: a GitHub reopen must un-strand a state entry
    that was correctly normalized to "closed" at the time but has since gone
    stale. Reproduces the confirmed live instance (issue #649 / PR #693): the
    issue carries its normal `pr_open` label (so the separate
    issue_active_label_with_open_pr self-heal has nothing to fix) but
    state.json's status is still the pre-reopen "closed" -- before this fix
    that was self-validating and the entry was stranded forever.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(693, "OPEN", head_ref="agent/issue-649-x")],
        issues=[_issue(649, [config.labels.pr_open], state="OPEN")],
    )
    state = empty_state()
    state["issues"]["649"] = {"number": 649, "status": "closed"}

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "issue_status_normalized"
    ]
    assert len(drift) == 1
    assert drift[0].issue_number == 649
    assert drift[0].new_status == PASSIVE_OPEN_STATUS

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["issues"]["649"]["status"] == PASSIVE_OPEN_STATUS


def test_both_closed_issue_is_unchanged_and_costs_no_extra_github_call() -> None:
    """Issue #789 / AC-2 / AC-5: the common case -- state status "closed" and
    the GitHub issue is genuinely still closed -- must be a no-op: no drift
    item (so no spurious event/log noise every pass) and, since re-examining
    "closed" entries now runs a GitHub-state lookup that used to be skipped
    entirely, no *additional* `gh.run` call beyond the two upfront list
    queries `detect_drift` always issues. `issues_by_number` is populated from
    that same `--state all` issue-list snapshot, so the lookup is a dict
    `.get()`, not a network call.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(900, [], state="CLOSED")])
    state = empty_state()
    state["issues"]["900"] = {"number": 900, "status": "closed"}

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.issue_number == 900] == []
    # Exactly the two unconditional snapshot queries (`pr list`, `issue list`)
    # -- no per-issue call was added for the closed entry.
    assert len(gh.run_calls) == 2


def test_closed_status_with_issue_absent_from_snapshot_emits_no_drift() -> None:
    """Issue #789 follow-up: a state entry with status "closed" whose issue
    number is absent from the GitHub issue-list snapshot entirely must NOT be
    treated as evidence the issue is gone. Before the explicit `issue is
    None` guard in the normalization loop, this fell through to
    `target_status = None` and `apply_fixes` would strip the "closed" status
    -- harmless today only by the accident that the repo's issue count sits
    under `_LIST_LIMIT`, so `issues_by_number` never actually drops a real
    closed issue. Once the repo passes that limit, every closed entry whose
    issue fell off the `--state all` page would get its status silently
    wiped on the very next reconcile pass, with no signal in the drift log
    to explain it. This test pins the guard directly -- it must fail against
    the unguarded version of the fix (verified via mutation check).
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[])  # issue 950 absent from the snapshot entirely
    state = empty_state()
    state["issues"]["950"] = {"number": 950, "status": "closed"}

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "issue_status_normalized"
    ]
    assert drift == []


@pytest.mark.parametrize("owned_status", sorted(ORCHESTRATOR_OWNED_ISSUE_STATUSES))
def test_orchestrator_owned_status_keeps_skip_behavior_on_closed_issue(
    owned_status: str,
) -> None:
    """Issue #789 / AC-3: every orchestrator-owned status (VALID_ISSUE_STATUSES
    minus the externally-derived "closed") must keep its exact pre-#789 skip
    behavior in the status-normalization sweep -- reconcile must not start
    overwriting escalated/dispatched/etc. Uses a GitHub issue that is CLOSED
    with no tracked PR: the one shape that *would* trigger normalization for
    a status outside the skip set, which is what makes this discriminating.
    A fix that accidentally narrowed the skip set (e.g. a typo'd literal at
    the call site instead of deriving from the frozenset) would surface here
    as a spurious issue_status_normalized drift item.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(prs=[], issues=[_issue(950, [], state="CLOSED")])
    state = empty_state()
    state["issues"]["950"] = {"number": 950, "status": owned_status}

    drift = [
        item
        for item in detect_drift(gh, state, config)
        if item.kind == "issue_status_normalized" and item.issue_number == 950
    ]
    assert drift == [], f"status {owned_status!r} was incorrectly re-normalized"


def test_pr_status_normalized_when_tracked_pr_missing_status() -> None:
    """A PR record the orchestrator is already tracking (has a state entry)
    but that never got a status written is normalized to the same passive
    placeholder issue records get.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(60, "OPEN", head_ref="agent/issue-45-x")],
        issues=[_issue(45, [config.labels.pr_open])],
    )
    state = empty_state()
    state["prs"]["60"] = {"issue_number": 45}  # no "status" key at all

    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "pr_status_normalized"
    ]
    assert len(drift) == 1
    assert drift[0].pr_number == 60
    assert drift[0].new_status == PASSIVE_OPEN_STATUS

    new_state = apply_fixes(gh, state, drift, config)

    assert new_state["prs"]["60"]["status"] == PASSIVE_OPEN_STATUS
    assert new_state["prs"]["60"]["issue_number"] == 45


def test_pr_status_normalization_does_not_trip_stalled_review_sweep(
    tmp_path: Path,
) -> None:
    """Issue #955 regression: ``pr_status_normalized`` used to write the
    literal "reviewing" -- the identical value ``review()`` writes when a
    reviewer really is coming -- into a tracked PR's status. workflow.py's
    #487 stalled-review sweep (``_detect_and_handle_stalled_reviews``) keys
    on exactly that pair (``status == "reviewing"`` and no
    ``review_dispatch_status`` claim at all) to detect "a review packet was
    generated but never dispatched", so it could not tell reconcile's
    self-heal placeholder apart from a genuinely undispatched packet --
    firing one spurious ``review_dispatch_stalled`` event per affected PR
    (production: PR #951, per the issue).

    Reproduces the real trigger shape: a ``prompt_path`` left behind by a
    ``review()`` run that crashed before recording ``status`` (reconcile's
    own comment on this drift kind), aged past the stale-claim timeout, so
    the sweep's file/age gates are satisfied and only the status-string
    comparison stands between it and a false positive.

    Before the fix (PASSIVE_OPEN_STATUS == "reviewing"): the sweep's elif
    branch matches and reaps a claim that was never made, emitting
    ``review_dispatch_stalled``. After the fix, the two statuses are
    distinct values and the sweep must not fire.
    """
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    reviews_dir = resolved_layout(config, tmp_path).reviews_dir
    reviews_dir.mkdir(parents=True, exist_ok=True)

    prompt_path = reviews_dir / "pr-100" / "review-prompt.md"
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text("packet", encoding="utf-8")
    old_mtime = (datetime.now(UTC) - timedelta(hours=1)).timestamp()
    os.utime(prompt_path, (old_mtime, old_mtime))

    state = empty_state()
    state["prs"]["100"] = {
        "number": 100,
        "issue_number": 10,
        "prompt_path": str(prompt_path),
        # no "status" key at all -- the crashed-before-first-status gap
    }
    save_state(paths.state_file, state)

    gh = FakeGitHub(
        prs=[_pr(100, "OPEN", head_ref="agent/issue-10-x")],
        issues=[_issue(10, [config.labels.pr_open])],
    )
    drift = [
        item for item in detect_drift(gh, state, config) if item.kind == "pr_status_normalized"
    ]
    assert len(drift) == 1
    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["prs"]["100"]["status"] == PASSIVE_OPEN_STATUS
    save_state(paths.state_file, new_state)

    _detect_and_handle_stalled_reviews(
        reviews_dir,
        paths.state_file,
        config,
        tmp_path / "repo",
        write_gate=_wg(paths.state_file),
    )

    final_state = load_state(paths.state_file)
    assert final_state["prs"]["100"]["status"] == PASSIVE_OPEN_STATUS
    assert final_state["prs"]["100"].get("review_dispatch_status") is None
    assert not any(
        event.get("kind") == "review_dispatch_stalled" for event in final_state.get("events", [])
    )


def test_valid_status_and_healthy_labels_produce_no_normalization_drift() -> None:
    """Baseline: an issue/PR pair that is already fully correct must never be
    flagged -- guards against false positives in the new sweeps.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(70, "OPEN", head_ref="agent/issue-50-x")],
        issues=[_issue(50, [config.labels.pr_open, config.labels.reviewing])],
    )
    state = empty_state()
    state["issues"]["50"] = {"number": 50, "status": "reviewing"}
    state["prs"]["70"] = {"issue_number": 50, "status": "reviewing"}

    drift = detect_drift(gh, state, config)

    assert [item for item in drift if item.kind == "issue_active_label_with_open_pr"] == []
    assert [item for item in drift if item.kind == "issue_status_normalized"] == []
    assert [item for item in drift if item.kind == "pr_status_normalized"] == []


def test_second_pass_after_orphan_repair_is_idempotent() -> None:
    """Running detect_drift again after apply_fixes with the post-fix labels
    and state must produce zero drift/events for the same issue -- the
    self-heal + status normalization must never loop forever.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "ready"}

    first_drift = detect_drift(gh, state, config)
    matches = [item for item in first_drift if item.kind == "issue_active_label_with_open_pr"]
    assert len(matches) == 1

    new_state = apply_fixes(gh, state, matches, config)

    # FakeGitHub is a dumb recorder -- it does not mutate its own `_issues`
    # label snapshot when add_issue_label/remove_issue_label are called.
    # Rebuild a second fake reflecting the labels exactly as they would look
    # after a real `gh` accepted the same add/remove calls.
    gh2 = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready, config.labels.pr_open])],
    )
    second_drift = detect_drift(gh2, new_state, config)

    assert [item for item in second_drift if item.issue_number == 40] == []


def test_escalated_status_zero_labels_converges_instead_of_self_heal() -> None:
    """An escalated issue whose human_needed label write failed (crash or
    label-API error between the status write and the label transition) has
    NO workflow labels at all -- exactly the zero-label shape the widened
    open-PR self-heal would otherwise silently re-arm as pr_open/reviewing,
    undoing a terminal-until-human escalation. Reconcile must treat the
    tracked status as ground truth and re-apply the label instead.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    assert len(issue_40_items) == 1
    item = issue_40_items[0]
    assert item.kind == "escalated_labels_converged"
    assert item.add_labels == (config.labels.human_needed,)
    assert item.remove_labels == ()
    # Self-heal must NOT fire for this issue.
    assert not any(
        i.kind == "issue_active_label_with_open_pr" for i in full_drift if i.issue_number == 40
    )

    new_state = apply_fixes(gh, state, issue_40_items, config)
    assert (40, config.labels.human_needed) in gh.labels_added
    # Status stays escalated -- convergence repairs labels, never status.
    assert new_state["issues"]["40"]["status"] == "escalated"


def test_mechanical_escalated_status_zero_labels_converges_to_operator_queue() -> None:
    """Issue #1266 counterpart of the judgment case above: a mechanically
    escalated issue (``reason_class == "mechanical"``) whose label write
    failed must converge to ``agent:operator-queue``, not
    ``agent:human-needed``."""
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated", "reason_class": "mechanical"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    assert len(issue_40_items) == 1
    item = issue_40_items[0]
    assert item.kind == "escalated_labels_converged"
    assert item.add_labels == (config.labels.operator_queue,)
    assert item.remove_labels == ()

    new_state = apply_fixes(gh, state, issue_40_items, config)
    assert (40, config.labels.operator_queue) in gh.labels_added
    assert (40, config.labels.human_needed) not in gh.labels_added
    assert new_state["issues"]["40"]["status"] == "escalated"


def test_mechanical_escalated_status_with_correct_label_does_not_clobber() -> None:
    """Issue #1266: a mechanically escalated issue that already carries
    ``agent:operator-queue`` on GitHub must produce NO *convergence* drift --
    proving the reason_class-aware expected-label derivation, not just a
    hardcoded ``human_needed`` membership check, decides "already correct".
    Before #1266 this exact shape (operator_queue present, human_needed
    absent) would have been misread as missing its terminal label and
    converged to human_needed, clobbering a correctly routed mechanical
    escalation on every reconcile pass.

    The orthogonal issue #947 ``terminal_state_stale`` alert still fires
    (age never observed, no timestamp seeded here) -- extended by #1266 to
    watch ``operator_queue`` the same way it already watched
    ``human_needed`` (see ``test_escalated_status_with_correct_labels_is_no_drift``
    for the pre-existing human_needed case this mirrors), so a mechanical
    escalation parked here forever is no longer invisible either.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready, config.labels.operator_queue])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated", "reason_class": "mechanical"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    convergence_items = [
        item for item in issue_40_items if item.kind == "escalated_labels_converged"
    ]
    assert convergence_items == []
    assert {item.kind for item in issue_40_items} == {"terminal_state_stale"}


def test_escalated_status_with_stale_active_label_strips_it() -> None:
    """Escalated in state, human_needed landed, but a stale active label
    survived a partial transition: converge to the escalated label set
    (human_needed only) rather than letting any repair path act on the
    active label.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[
            _issue(
                40,
                [config.labels.ready, config.labels.human_needed, config.labels.needs_rework],
            )
        ],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated"}

    full_drift = detect_drift(gh, state, config)
    issue_40_items = [item for item in full_drift if item.issue_number == 40]

    # Issue #947: any OPEN issue carrying `human_needed` also gets a
    # `terminal_state_stale` alert (age unknown -> "never observed" here,
    # since no state_path/timestamp is supplied) alongside whatever
    # label-convergence drift this test is actually pinning. Assert the
    # convergence item specifically rather than the raw count.
    convergence_items = [
        item for item in issue_40_items if item.kind == "escalated_labels_converged"
    ]
    assert len(convergence_items) == 1
    item = convergence_items[0]
    assert item.add_labels == ()
    assert item.remove_labels == (config.labels.needs_rework,)
    assert {item.kind for item in issue_40_items} == {
        "escalated_labels_converged",
        "terminal_state_stale",
    }


def test_escalated_status_with_correct_labels_is_no_drift() -> None:
    """An escalated issue whose labels already reflect it (human_needed, no
    actives) must produce zero *label-convergence* drift -- the convergence
    check is idempotent. Issue #947's orthogonal `terminal_state_stale` alert
    still fires (age never observed, no timestamp seeded here) -- that is
    the intended new behavior, not label-convergence drift re-appearing.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[_pr(50, "OPEN", head_ref="agent/issue-40-x")],
        issues=[_issue(40, [config.labels.ready, config.labels.human_needed])],
    )
    state = empty_state()
    state["issues"]["40"] = {"number": 40, "status": "escalated"}

    full_drift = detect_drift(gh, state, config)
    issue_40_kinds = {item.kind for item in full_drift if item.issue_number == 40}
    assert issue_40_kinds == {"terminal_state_stale"}


def test_no_open_pr_repair_skips_terminal_labeled_issue() -> None:
    """The no-open-PR relabel repair must never make a terminal-labeled
    (human_needed/done) issue dispatchable again by re-adding `ready` --
    only the terminal+active contradiction repair may touch it.
    """
    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[
            _issue(
                41,
                [config.labels.ready, config.labels.human_needed, config.labels.in_progress],
            )
        ],
    )
    state = empty_state()

    full_drift = detect_drift(gh, state, config)
    kinds = {item.kind for item in full_drift if item.issue_number == 41}
    assert "issue_active_label_no_open_pr" not in kinds
    # Issue #947: terminal_state_stale also fires alongside the
    # terminal+active contradiction repair -- both are legitimate, orthogonal
    # findings for the same issue.
    assert kinds == {"done_label_with_active_labels", "terminal_state_stale"}


def test_valid_issue_statuses_covers_every_assigned_status_literal() -> None:
    """Tripwire: reconcile's normalization sweep strips any issue status
    outside VALID_ISSUE_STATUSES, so a status some workflow code path
    assigns but the frozenset omits is silently erased by the next repair
    pass -- which is how ``manifest_written``/``dispatch_failed`` records
    would have lost their in-flight/dispatch-cap bookkeeping. Scan the
    package source for every status literal written anywhere and force each
    new one to be explicitly classified as an issue status or a
    PR/event-only status.
    """
    import re
    from pathlib import Path

    import charlie_work
    from charlie_work.state import VALID_ISSUE_STATUSES

    pattern = re.compile(
        r'["\']status["\']\s*(?::|\]\s*=)\s*["\']([a-z_]+)["\']'  # dict key / subscript
        # bare local later stored under "status", or the lanes' ``restored_status=``
        # keyword: since issue #3099 both dispatch lanes hand the failed-launch
        # status literal to ``worker_launch_outcome.record_failed_launch`` as
        # ``restored_status=``, and the module stores it on the issue record.
        # (``previous_status=`` is only an Event payload value, never stored.)
        r"|\b(?:restored_)?status\s*=\s*[\"']([a-z_]+)[\"']"
    )
    found: set[str] = set()
    # rglob, not glob: since Track 2 Phase B the status-assigning code paths
    # (e.g. _dispatch_impl's manifest_written/dispatch_failed bookkeeping) live
    # in charlie_work/orchestration/ submodules, so a non-recursive top-level
    # scan would go blind to them and the tripwire below would silently rot.
    for py in Path(charlie_work.__file__).parent.rglob("*.py"):
        for match in pattern.finditer(py.read_text(encoding="utf-8")):
            found.add(match.group(1) or match.group(2))

    # Statuses that only ever appear on PR records or event payloads, never
    # on issues[n]["status"]. A new literal landing in neither set fails
    # this test and forces explicit classification by the author.
    pr_or_event_only = {
        "merged",
        "janitor_blocked",
        "mergequeue",
        "pending",
        "unclaimed",
        # Issue #1844: LocalMergeOutcome.status / merge-gate per-entry
        # "outcome" values -- merge-attempt results on PR-lane records and
        # result payloads, never an issue workflow status.
        "already",
        "conflict",
        "deferred",
        "error",
        # github_transport.json_read._RUN_FIELDS maps gh's ``status`` field name
        # to the REST workflow-run key of the same name: a field-name mapping,
        # not an assigned workflow status.
        "status",
        # ``queued`` is a workflow-run filter value, never an issue status.
        "queued",
        # Issue #3121: a foreman *item* status (foremen/*/items.json's
        # open/snoozed/answered/dismissed domain) -- the dashboard's read side
        # (now_read_foremen) decodes an absent/unknown item status to it, and it
        # never lands on issues[n]["status"].
        "open",
    }

    unclassified = found - VALID_ISSUE_STATUSES - pr_or_event_only
    assert unclassified == set(), (
        f"status literals {sorted(unclassified)} are assigned in src/charlie_work "
        "but are classified neither as issue statuses (state.VALID_ISSUE_STATUSES) "
        "nor as PR/event-only statuses (this test's allowlist); classify them or "
        "reconcile's normalization sweep will strip them from live records"
    )
    # And the scan itself must keep seeing the two statuses whose omission
    # motivated it -- if the regex rots, this fails loudly instead of the
    # tripwire silently going blind.
    assert {"manifest_written", "dispatch_failed"} <= found


def test_closed_issue_with_dispatch_failed_status_is_finalized() -> None:
    """Adding dispatch_failed/manifest_written to VALID_ISSUE_STATUSES made
    the normalization sweep skip them -- so ACTIVE_STATE_STATUSES must
    include them, or a closed-on-GitHub issue stuck in either status is
    invisible to BOTH finalization sweeps and never reaches 'closed'.
    """
    config = OrchestratorConfig()
    for stuck_status in ("dispatch_failed", "manifest_written"):
        gh = FakeGitHub(prs=[], issues=[_issue(90, [], state="CLOSED")])
        state = empty_state()
        state["issues"]["90"] = {"number": 90, "status": stuck_status}

        drift = [
            item
            for item in detect_drift(gh, state, config)
            if item.kind == "state_active_status_issue_closed"
        ]
        assert len(drift) == 1, f"no finalization drift for status {stuck_status!r}"
        new_state = apply_fixes(gh, state, drift, config)
        assert new_state["issues"]["90"]["status"] == "closed"


def test_active_state_statuses_is_valid_minus_deliberate_exclusions() -> None:
    """Structural invariant: the normalization sweep skips everything in
    VALID_ISSUE_STATUSES, so any valid status missing from
    ACTIVE_STATE_STATUSES (beyond the deliberate exclusions) is invisible to
    both sweeps -- a new status added to one set but not the other recreates
    the dead zone this pins down.
    """
    from charlie_work.reconcile import ACTIVE_STATE_STATUSES
    from charlie_work.state import VALID_ISSUE_STATUSES

    deliberate_exclusions = {"closed", "approved", "blocked"}
    assert ACTIVE_STATE_STATUSES == VALID_ISSUE_STATUSES - deliberate_exclusions


def test_detect_drift_finalizes_closed_escalated_issue_on_local_backend(
    tmp_path: Path,
) -> None:
    """Issue #1969: ``detect_drift`` takes its local issue branch on a
    ``LocalFileGitHub`` and ``state_active_status_issue_closed`` fires for a
    state entry still parked at ``escalated`` after the issue file was
    closed -- the repair path ``_maybe_reconcile_drift`` made unreachable by
    skipping every pass on a non-publishing backend.
    """
    config = OrchestratorConfig()
    issues_dir = tmp_path / "docs" / "issues"
    _write_local_issue(
        issues_dir,
        131,
        "closed-escalated",
        "closed escalated",
        "closed",
        f"[{config.labels.done}]",
        "merged already.",
    )
    gh = LocalFileGitHub(
        repo_root=tmp_path,
        issues_dir=issues_dir,
        state_dir=".var/charlie-work",
    )
    state = empty_state()
    state["issues"]["131"] = {"number": 131, "status": "escalated"}

    drift = detect_drift(gh, state, config)

    assert [item.kind for item in drift] == ["state_active_status_issue_closed"]
    new_state = apply_fixes(gh, state, drift, config)
    assert new_state["issues"]["131"]["status"] == "closed"


def test_open_escalated_issue_is_untouched_on_local_backend(tmp_path: Path) -> None:
    """D-2 invariant on a real ``LocalFileGitHub``: an issue that is still
    OPEN with the escalation label matching its state entry produces no
    drift at all -- reconcile must never strip a live escalation.
    """
    config = OrchestratorConfig()
    issues_dir = tmp_path / "docs" / "issues"
    _write_local_issue(
        issues_dir,
        132,
        "open-escalated",
        "open escalated",
        "open",
        f"[{config.labels.human_needed}]",
        "waiting on human.",
    )
    gh = LocalFileGitHub(
        repo_root=tmp_path,
        issues_dir=issues_dir,
        state_dir=".var/charlie-work",
    )
    state = empty_state()
    state["issues"]["132"] = {
        "number": 132,
        "status": "escalated",
        # Stamped now so terminal_state_stale's >=2-day alert does not add an
        # unrelated drift item -- this test pins "no drift", not "no repair".
        "terminal_since": datetime.now(UTC).isoformat(),
    }

    assert detect_drift(gh, state, config) == []


def test_pr_surface_detectors_answer_empty_on_local_backend(tmp_path: Path) -> None:
    """Issue #1969: the three PR-surface detectors ``_reconcile_locked``
    composes must return ``[]`` on a backend that cannot host pull requests
    rather than letting ``_fetch_prs``'s ``gh.run`` raise ``GitHubError``.

    ``mergequeue_label`` is configured so the mergequeue detectors actually
    reach the fetch -- an unset label would short-circuit them earlier and
    mask a missing capability guard.
    """
    issues_dir = tmp_path / "docs" / "issues"
    issues_dir.mkdir(parents=True)
    gh = LocalFileGitHub(
        repo_root=tmp_path,
        issues_dir=issues_dir,
        state_dir=".var/charlie-work",
    )
    config = OrchestratorConfig(
        auto_merge=AutoMergeConfig(mergequeue_label="mergequeue"),
    )

    assert detect_aviator_stale_blocked(gh, config, repo_root=tmp_path) == []
    assert detect_mergequeue_not_approved(gh, config, repo_root=tmp_path) == []
    assert detect_mergequeue_wedged(gh, config, empty_state(), repo_root=tmp_path) == []
