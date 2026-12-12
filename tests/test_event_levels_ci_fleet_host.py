"""ci-fleet's host kinds (host I/O, leak drain) carry the levels its design assigns.

ci-fleet logs through this package's sink, and ``test_event_kind_registry_exhaustive``
fails on any of its kinds without an entry. This file pins the *level* of each:
the eight that need an operator's eye are warnings, the rest are info. It also
pins the six kinds ci-fleet 0.8.5 added -- registered ahead of the lock bump so
adopting that release was a dependency-only change (issue #3227) -- and the two
kinds ci-fleet 0.8.6 added, registered in the change that moved the lock to it
(issue #3622).
"""

from __future__ import annotations

import pytest

from charlie_work.dashboard.rollup_derive import is_classified
from charlie_work.instrumentation import _LEVEL_BY_KIND, has_level_entry

WARNING = (
    "host_reboot_due",
    "host_leak_warn",
    "host_io_fallback",
    "host_io_hold",
    "host_io_exclusions_applied",
    "host_io_exclusions_failed",
    "host_io_exclusions_pending",
    "host_io_verify_failed",
)
INFO = (
    "host_io_unprovisioned",
    "host_io_invalid",
    "host_io_converged",
    "host_io_reverted",
    "host_io_converge_failed",
    "host_io_rollout_complete",
    "host_io_finalize_requested",
    "host_io_ab_result",
    "host_drain_started",
    "host_drained",
    "host_drain_cleared",
    "host_probe_stale",
)


@pytest.mark.parametrize("kind", WARNING)
def test_ci_fleet_host_kind_is_a_warning(kind: str) -> None:
    assert _LEVEL_BY_KIND.get(kind) == "warning"


@pytest.mark.parametrize("kind", INFO)
def test_ci_fleet_host_kind_is_info(kind: str) -> None:
    assert _LEVEL_BY_KIND.get(kind) == "info"


@pytest.mark.parametrize(
    ("kind", "level"),
    [
        ("runner_keepalive_pass", "info"),
        ("runner_registration_restored", "info"),
        ("host_io_hold_persisting", "warning"),
        ("host_io_gate_waiting", "info"),
        ("host_io_hold_excused", "info"),
        ("host_io_idle_unproven", "info"),
    ],
)
def test_next_release_kind_is_registered_leveled_and_rollup_classified(
    kind: str, level: str
) -> None:
    """Issue #3227: the six kinds ci-fleet 0.8.5 added are registered and leveled.

    They were registered while the lock was still at 0.8.4, where the emit sites
    did not exist and the scanner in ``test_event_kind_registry_exhaustive``
    could not see them. With 0.8.5 locked the scanner covers registration; this
    test still pins each kind's level. A level file also makes the rollup
    classify the kind (ignored by default; no handler or ``KNOWN_IGNORED`` entry
    is needed), so ``is_classified`` is pinned here too.
    """
    assert has_level_entry(kind)
    assert _LEVEL_BY_KIND[kind] == level
    assert is_classified(kind)


@pytest.mark.parametrize(
    ("kind", "level"),
    [
        ("runner_health_env_gap", "warning"),
        ("fleet_health", "info"),
    ],
)
def test_ci_fleet_0_8_6_kind_is_registered_leveled_and_rollup_classified(
    kind: str, level: str
) -> None:
    """Issue #3622: the two kinds ci-fleet 0.8.6 added are registered and leveled.

    ``runner_health_env_gap`` is emitted with a literal kind, so the scanner in
    ``test_event_kind_registry_exhaustive`` covers its registration. ``fleet_health``
    is emitted through a module constant the scanner does not resolve, so this
    test is the only thing that fails if its level file is removed.
    """
    assert has_level_entry(kind)
    assert _LEVEL_BY_KIND[kind] == level
    assert is_classified(kind)
