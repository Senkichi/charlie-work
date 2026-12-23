from __future__ import annotations

from charlie_work.attachment_contracts.model import AttachmentPoint, KindStats
from charlie_work.attachment_contracts.outliers import (
    FLOOR,
    saturate,
    saturate_all,
    saturate_all_with_fences,
    saturate_with_fence,
)


def _point(
    identity: str,
    count: int,
    kind: str = "class",
    ledger: bool = False,
    trivial: bool = False,
) -> AttachmentPoint:
    return AttachmentPoint(
        kind=kind,  # type: ignore[arg-type]
        identity=identity,
        file=f"src/{identity}.py",
        members=tuple(f"m{i}" for i in range(count)),
        is_linear_ledger=ledger,
        is_structurally_trivial=trivial,
    )


def test_floor_is_four() -> None:
    assert FLOOR == 4


def test_below_floor_nothing_saturated() -> None:
    points = (_point("a", 1), _point("b", 2), _point("c", 100))
    verdicts = saturate(points, "class")
    assert len(verdicts) == 3
    assert all(v.saturated is False for v in verdicts)
    assert all(v.population == 3 for v in verdicts)
    assert all(v.boundary == 0.0 and v.q3 == 0.0 and v.iqr == 0.0 for v in verdicts)


def test_at_floor_saturates_extreme_outlier() -> None:
    points = (_point("a", 1), _point("b", 2), _point("c", 3), _point("d", 10))
    verdicts = {v.point.identity: v for v in saturate(points, "class")}
    assert verdicts["a"].saturated is False
    assert verdicts["b"].saturated is False
    assert verdicts["c"].saturated is False
    assert verdicts["d"].saturated is True
    assert verdicts["d"].q3 == 3.0
    assert verdicts["d"].iqr == 2.0
    assert verdicts["d"].boundary == 6.0
    assert verdicts["d"].population == 4


def test_exact_tie_at_boundary_is_not_saturated() -> None:
    points = (_point("a", 2), _point("b", 5), _point("c", 6), _point("d", 12))
    verdicts = {v.point.identity: v for v in saturate(points, "class")}
    assert verdicts["d"].boundary == 12.0
    assert verdicts["d"].point.member_count == 12
    assert verdicts["d"].saturated is False, "exact tie at boundary must not saturate"


def test_five_points_one_extreme_outlier() -> None:
    points = (
        _point("a", 1),
        _point("b", 2),
        _point("c", 3),
        _point("d", 4),
        _point("e", 20),
    )
    verdicts = {v.point.identity: v for v in saturate(points, "class")}
    assert verdicts["e"].saturated is True
    assert verdicts["e"].boundary == 7.0
    for ident in ("a", "b", "c", "d"):
        assert verdicts[ident].saturated is False


def test_ledger_points_excluded_from_distribution_and_never_saturated() -> None:
    non_ledger = (_point("a", 1), _point("b", 2), _point("c", 3), _point("d", 4))
    ledger = _point("migration_ledger", 50, ledger=True)
    points = non_ledger + (ledger,)

    verdicts = saturate(points, "class")
    identities = {v.point.identity for v in verdicts}
    assert "migration_ledger" not in identities
    assert len(verdicts) == 4

    assert all(v.population == 4 for v in verdicts)

    for v in verdicts:
        assert v.boundary == 6.0


def test_structurally_trivial_points_excluded_from_distribution_and_never_saturated() -> None:
    real = (_point("a", 1), _point("b", 2), _point("c", 3), _point("d", 10))
    trivial = tuple(_point(f"trivial{i}", 1, trivial=True) for i in range(20))
    points = real + trivial

    verdicts = saturate(points, "class")
    identities = {v.point.identity for v in verdicts}

    assert identities == {"a", "b", "c", "d"}
    assert all(v.population == 4 for v in verdicts)
    verdict_by_id = {v.point.identity: v for v in verdicts}
    assert verdict_by_id["d"].boundary == 6.0
    assert verdict_by_id["d"].saturated is True


def test_saturate_only_considers_matching_kind() -> None:
    class_points = (_point("a", 1, kind="class"), _point("b", 2, kind="class"))
    other_points = (_point("c", 100, kind="typer_app"),)
    verdicts = saturate(class_points + other_points, "class")
    assert {v.point.identity for v in verdicts} == {"a", "b"}


def test_zero_member_points_excluded_from_population_and_get_no_verdict() -> None:
    zero_member = tuple(_point(f"empty{i}", 0) for i in range(5))
    real = (_point("a", 1), _point("b", 2), _point("c", 3), _point("d", 10))
    points = zero_member + real

    verdicts = saturate(points, "class")
    identities = {v.point.identity for v in verdicts}

    assert identities == {"a", "b", "c", "d"}
    assert all(v.population == 4 for v in verdicts)
    verdict_by_id = {v.point.identity: v for v in verdicts}
    assert verdict_by_id["d"].boundary == 6.0
    assert verdict_by_id["d"].saturated is True


def test_iqr_zero_degenerate_fence_never_saturates() -> None:
    points = (
        _point("a", 4),
        _point("b", 4),
        _point("c", 4),
        _point("d", 4),
        _point("e", 5),
    )
    verdicts = {v.point.identity: v for v in saturate(points, "class")}
    assert all(v.saturated is False for v in verdicts.values())
    assert verdicts["e"].iqr == 0.0
    assert verdicts["e"].q3 == 4.0


def test_saturate_all_concatenates_across_kinds() -> None:
    points = (
        _point("a1", 1, kind="class"),
        _point("a2", 2, kind="class"),
        _point("a3", 3, kind="class"),
        _point("a4", 30, kind="class"),
        _point("b1", 1, kind="typer_app"),
        _point("b2", 2, kind="typer_app"),
        _point("b3", 3, kind="typer_app"),
        _point("b4", 30, kind="typer_app"),
    )
    verdicts = saturate_all(points, ("class", "typer_app"))
    saturated_idents = {v.point.identity for v in verdicts if v.saturated}
    assert saturated_idents == {"a4", "b4"}
    assert len(verdicts) == 8


def test_saturate_with_fence_uses_frozen_boundary_not_live_population() -> None:
    freeze_points = (
        _point("a", 1),
        _point("b", 2),
        _point("c", 3),
        _point("d", 4),
        _point("e", 6),
        _point("f", 8),
        _point("P", 16),
        _point("big", 20),
    )
    live_verdicts = {v.point.identity: v for v in saturate(freeze_points, "class")}
    assert live_verdicts["big"].saturated is True
    assert live_verdicts["P"].saturated is False
    assert live_verdicts["P"].boundary == 17.0

    frozen = KindStats(kind="class", q3=8.0, iqr=6.0, boundary=17.0, population=8)

    augmented = freeze_points + (_point("median", 8),)
    live_aug = {v.point.identity: v for v in saturate(augmented, "class")}
    assert live_aug["P"].saturated is True, "positive control: live fence moved and saturated P"
    assert live_aug["P"].boundary == 15.5

    frozen_verdicts = {
        v.point.identity: v for v in saturate_with_fence(augmented, "class", frozen)
    }
    assert frozen_verdicts["P"].saturated is False
    assert frozen_verdicts["P"].boundary == 17.0
    assert frozen_verdicts["P"].population == 8
    assert frozen_verdicts["big"].saturated is True
    assert frozen_verdicts["median"].saturated is False


def test_saturate_with_fence_reproduces_floor_guard_against_frozen_population() -> None:
    frozen = KindStats(kind="class", q3=0.0, iqr=0.0, boundary=0.0, population=3)
    points = (
        _point("a", 1),
        _point("b", 2),
        _point("c", 3),
        _point("d", 4),
        _point("big", 50),
    )
    verdicts = saturate_with_fence(points, "class", frozen)
    assert all(v.saturated is False for v in verdicts)
    assert all(v.boundary == 0.0 for v in verdicts)


def test_saturate_with_fence_reproduces_degenerate_iqr_guard() -> None:
    frozen = KindStats(kind="class", q3=4.0, iqr=0.0, boundary=4.0, population=4)
    points = (
        _point("a", 4),
        _point("b", 4),
        _point("c", 4),
        _point("d", 4),
        _point("e", 5),
    )
    verdicts = {v.point.identity: v for v in saturate_with_fence(points, "class", frozen)}
    assert all(v.saturated is False for v in verdicts.values())
    assert verdicts["e"].boundary == 4.0


def test_saturate_with_fence_excludes_ledger_and_trivial_like_saturate() -> None:
    frozen = KindStats(kind="class", q3=3.0, iqr=2.0, boundary=6.0, population=4)
    real = (_point("a", 1), _point("b", 2), _point("c", 3), _point("d", 10))
    ledger = _point("ledger", 50, ledger=True)
    trivial = _point("trivial", 1, trivial=True)
    verdicts = {
        v.point.identity: v for v in saturate_with_fence(real + (ledger, trivial), "class", frozen)
    }
    assert "ledger" not in verdicts
    assert "trivial" not in verdicts
    assert verdicts["d"].saturated is True


def test_saturate_all_with_fences_only_yields_verdicts_for_frozen_kinds() -> None:
    fences = {"class": KindStats(kind="class", q3=3.0, iqr=2.0, boundary=6.0, population=4)}
    points = (
        _point("a", 1, kind="class"),
        _point("b", 2, kind="class"),
        _point("c", 3, kind="class"),
        _point("d", 10, kind="class"),
        _point("newkind", 100, kind="typer_app"),
    )
    verdicts = saturate_all_with_fences(points, fences)
    idents = {v.point.identity for v in verdicts}
    assert "newkind" not in idents
    assert {v.point.kind for v in verdicts} == {"class"}
