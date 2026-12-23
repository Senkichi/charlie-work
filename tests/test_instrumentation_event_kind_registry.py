from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from _instrumentation_kind_scanner import (
    _ALLOWED_UNRESOLVED_KIND_SITES,
    _known_level,
    _scan_event_kinds,
    _scan_sweep_append_kinds,
)
from charlie_work.instrumentation import (
    EXPECTED_OPERATIONAL_KINDS,
    _LEVEL_BY_KIND,
    close_db,
    log_event,
    read_event_log,
)


@pytest.fixture(autouse=True)
def _close_db_after_test(tmp_path: Path) -> None:
    yield
    close_db(tmp_path / "state.json")
    close_db(tmp_path / "subdir" / "state.json")
    close_db(tmp_path / "nonexistent_dir" / "state.json")


def test_event_kind_registry_exhaustive() -> None:
    src_root = Path(__file__).parents[1] / "src" / "charlie_work"
    used, unresolved = _scan_event_kinds(src_root)

    spec = importlib.util.find_spec("ci_fleet")
    if spec is not None and spec.origin:
        ci_root = Path(spec.origin).parent
        ci_used, _ci_unresolved_not_enforced_here = _scan_event_kinds(ci_root)
        used |= ci_used

    unregistered = {k for k in used if not _known_level(k)}
    assert not unregistered, f"unregistered event kinds: {sorted(unregistered)}"

    allowed_keys = {site.key for site in _ALLOWED_UNRESOLVED_KIND_SITES}
    found_keys = {site.key for site in unresolved}

    unaccounted = [site for site in unresolved if site.key not in allowed_keys]
    assert not unaccounted, (
        "unresolved event-kind expression(s) not in _ALLOWED_UNRESOLVED_KIND_SITES "
        "(either make the expression statically resolvable, pass an explicit "
        "level= at the call site, or add a reasoned allow-list entry): "
        + "; ".join(
            f"{site.path}:{site.lineno} in {site.scope}(): `{site.source}`" for site in unaccounted
        )
    )

    stale = [site for site in _ALLOWED_UNRESOLVED_KIND_SITES if site.key not in found_keys]
    assert not stale, (
        "_ALLOWED_UNRESOLVED_KIND_SITES entry no longer matches any unresolved "
        "site -- remove it or update it to match the current source: "
        + "; ".join(f"{site.path} in {site.scope}(): `{site.source}`" for site in stale)
    )


def test_review_dispatch_skipped_ci_red_kind_registered_matches_family() -> None:
    assert "review_dispatch_skipped_ci_red" in _LEVEL_BY_KIND
    assert _LEVEL_BY_KIND["review_dispatch_skipped_ci_red"] == "info"
    assert "review_dispatch_skipped_ci_red".startswith("review_dispatch_")

    retrigger_kinds = {
        kind
        for kind in _LEVEL_BY_KIND
        if kind.startswith("review_dispatch_") and "retrigger" in kind
    }
    assert not retrigger_kinds, (
        f"no retrigger-family kind may be registered by this item (W17's job): {retrigger_kinds}"
    )


def test_expected_operational_kinds_are_all_registered_warnings() -> None:
    assert EXPECTED_OPERATIONAL_KINDS, "the set must not be empty"
    for kind in EXPECTED_OPERATIONAL_KINDS:
        assert kind in _LEVEL_BY_KIND, f"{kind} is not registered in _LEVEL_BY_KIND"
        assert _LEVEL_BY_KIND[kind] == "warning", (
            f"{kind} is registered at level {_LEVEL_BY_KIND[kind]!r}, not 'warning' -- "
            "bucketing only makes sense for warning-level kinds"
        )


def test_self_deploy_event_kind_only_returns_registered_kinds() -> None:
    from charlie_work.supervise import SelfDeployResult, _self_deploy_event_kind

    failed = SelfDeployResult(ok=False, pulled=False, changed=False, synced=False)
    succeeded_changed = SelfDeployResult(ok=True, pulled=True, changed=True, synced=True)
    succeeded_venv_repaired = SelfDeployResult(
        ok=True, pulled=True, changed=False, synced=False, venv_repaired=True
    )
    skipped = SelfDeployResult(ok=True, pulled=True, changed=False, synced=False)

    for result in (failed, succeeded_changed, succeeded_venv_repaired, skipped):
        kind = _self_deploy_event_kind(result)
        assert _known_level(kind), f"{kind} (from {result}) is not registered"

    assert _self_deploy_event_kind(failed) == "self_deploy_failed"
    assert _self_deploy_event_kind(succeeded_changed) == "self_deploy_succeeded"
    assert _self_deploy_event_kind(succeeded_venv_repaired) == "self_deploy_succeeded"
    assert _self_deploy_event_kind(skipped) == "self_deploy_skipped"


def test_sweep_event_append_kinds_are_registered() -> None:
    src_root = Path(__file__).parents[1] / "src" / "charlie_work"
    found, unresolved = _scan_sweep_append_kinds(src_root)

    assert not unresolved, (
        "sweep_events.append((kind, payload)) site(s) with an unresolvable "
        "kind element -- make it a literal or trace it manually: " + "; ".join(unresolved)
    )
    assert found, "expected at least one sweep_events.append((kind, payload)) call site"
    unregistered = {k for k in found if not _known_level(k)}
    assert not unregistered, f"unregistered sweep_events kinds: {sorted(unregistered)}"


def test_every_emitted_kind_is_rollup_classified() -> None:
    from charlie_work.dashboard.rollup_derive import (
        KNOWN_IGNORED,
        SWEEP_SUFFIX,
        is_classified,
    )

    src_root = Path(__file__).parents[1] / "src" / "charlie_work"
    used, _unresolved = _scan_event_kinds(src_root)
    spec = importlib.util.find_spec("ci_fleet")
    if spec is not None and spec.origin:
        ci_used, _ci_unresolved = _scan_event_kinds(Path(spec.origin).parent)
        used |= ci_used
    swept, unresolved_sweeps = _scan_sweep_append_kinds(src_root)
    assert not unresolved_sweeps
    kinds = used | swept | {k + SWEEP_SUFFIX for k in swept} | set(_LEVEL_BY_KIND)

    unclassified = sorted(k for k in kinds if not is_classified(k))
    assert not unclassified, (
        "emitted event kind(s) the dashboard rollup classifies as nothing -- register "
        "a level file in event_levels/, add a derive handler, or add a one-line "
        "KNOWN_IGNORED reason in dashboard/rollup_derive.py: " + ", ".join(unclassified)
    )
    assert all(reason.strip() for reason in KNOWN_IGNORED.values()), (
        "every KNOWN_IGNORED entry needs a non-empty one-line reason"
    )


def test_issue_910_active_kinds_are_error_or_warning(tmp_path: Path) -> None:
    expected = {
        "review_verdict_missed": "error",
        "review_dispatch_escalated": "error",
        "merge_failed_attempt_alarm": "error",
        "dispatch_blocked_chain_dead": "error",
        "flake_rerun_failed": "warning",
        "quota_probe_failed": "warning",
        "janitor_rework_escalated": "error",
        "merge_deferred_stale_base_alarm": "error",
        "janitor_rework_stalled": "warning",
        "supervise_relaunch_cap_reached": "warning",
    }
    for kind, level in expected.items():
        assert _LEVEL_BY_KIND[kind] == level, f"{kind} should be {level!r}"


def test_issue_910_latent_kinds_are_classified(tmp_path: Path) -> None:
    expected = {
        "infra_rerun_failed": "warning",
        "infra_rerun_escalated": "error",
        "reconcile_pass_failed": "error",
        "session_budget_exceeded": "warning",
        "deescalation_cap_exhausted": "warning",
        "required_changes_vacuous": "warning",
        "rescue_review_escalated": "error",
        "janitor_rework_cycle_failed": "error",
        "worktree_foreign_writer": "warning",
    }
    for kind, level in expected.items():
        assert _LEVEL_BY_KIND[kind] == level, f"{kind} should be {level!r}"


def test_pre_review_rework_routed_is_warning_not_error() -> None:
    assert _LEVEL_BY_KIND["pre_review_rework_routed"] == "warning"


def test_sweep_inherits_base_level(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    log_event(state_path, "review_dispatch_stalled_sweep", {"count": 3})
    log_event(state_path, "orphaned_worker_drift_sweep", {"count": 5})
    log_event(state_path, "unknown_kind_sweep", {"count": 1})

    events = read_event_log(state_path)
    levels = {e["kind"]: e["level"] for e in events}
    assert levels["review_dispatch_stalled_sweep"] == "error"
    assert levels["orphaned_worker_drift_sweep"] == "info"
    assert levels["unknown_kind_sweep"] == "info"
