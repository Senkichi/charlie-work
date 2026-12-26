from __future__ import annotations

from charlie_work.attachment_contracts.ledger import classify_ledger


def test_empty_members_not_a_ledger() -> None:
    assert classify_ledger([]) is False


def test_contiguous_v1_to_v5_is_a_ledger() -> None:
    members = ["_migrate_v1", "_migrate_v2", "_migrate_v3", "_migrate_v4", "_migrate_v5"]
    assert classify_ledger(members) is True


def test_single_skipped_number_still_a_ledger() -> None:
    members = ["_migrate_v1", "_migrate_v2", "_migrate_v4", "_migrate_v5"]
    assert classify_ledger(members) is True


def test_gap_of_two_breaks_ledger() -> None:
    members = ["_migrate_v1", "_migrate_v2", "_migrate_v5"]
    assert classify_ledger(members) is False


def test_non_numbered_intruder_dilutes_dominance_below_threshold() -> None:
    members = ["_migrate_v1", "_migrate_v2", "_migrate_v3", "helper", "other_helper"]
    assert classify_ledger(members) is False


def test_below_match_floor_even_with_full_dominance() -> None:
    members = ["_migrate_v1", "_migrate_v2", "helper"]
    assert classify_ledger(members) is False


def test_duplicate_number_breaks_strict_increase() -> None:
    members = ["_migrate_v1", "_migrate_v2", "_migrate_v2"]
    assert classify_ledger(members) is False


def test_dominance_exactly_at_threshold_passes() -> None:
    members = ["_migrate_v1", "_migrate_v2", "_migrate_v3", "_migrate_v4", "_apply_m1"]
    assert classify_ledger(members) is True


def test_different_prefix_dilution_below_threshold() -> None:
    members = ["_migrate_v1", "_migrate_v2", "_migrate_v3", "_apply_m1"]
    assert classify_ledger(members) is False


def test_names_without_trailing_digits_never_match() -> None:
    members = ["step_one", "step_two", "step_three", "step_four"]
    assert classify_ledger(members) is False
