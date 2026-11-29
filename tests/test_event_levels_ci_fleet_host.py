"""ci-fleet's host kinds (host I/O, leak drain) carry the levels its design assigns.

ci-fleet logs through this package's sink, and ``test_event_kind_registry_exhaustive``
fails on any of its kinds without an entry. This file pins the *level* of each:
the eight that need an operator's eye are warnings, the rest are info. It also
pins the six kinds the next ci-fleet release (the one after 0.8.4) will emit --
registered ahead of the lock bump so adopting that release is a lockfile-only
change (issue #3227).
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
    """Issue #3227: the six kinds the next ci-fleet release emits are registered now.

    The emit sites do not exist in the locked ci_fleet 0.8.4, so the scanner in
    ``test_event_kind_registry_exhaustive`` cannot see them yet -- this test is
    what checks the registration ahead of the lock bump. A level file also makes
    the rollup classify the kind (ignored by default; no handler or
    ``KNOWN_IGNORED`` entry is needed), so ``is_classified`` is pinned here too.
    """
    assert has_level_entry(kind)
    assert _LEVEL_BY_KIND[kind] == level
    assert is_classified(kind)
