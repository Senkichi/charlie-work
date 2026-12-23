from __future__ import annotations

import pytest

from charlie_work.config import LabelConfig
from charlie_work.escalation import (
    _escalation_edge,
    _escalation_label,
    _repair_reason_class,
)

_EDGE_MATRIX = [
    ("escalated", "mechanical", "operator_queued"),
    ("escalated", "judgment", "escalated"),
    ("redispatch_escalated", "mechanical", "redispatch_operator_queued"),
    ("redispatch_escalated", "judgment", "redispatch_escalated"),
    ("blocked", "mechanical", "blocked"),
    ("blocked", "judgment", "blocked"),
]


@pytest.mark.parametrize("edge,reason_class,expected", _EDGE_MATRIX)
def test_escalation_edge_matrix(edge: str, reason_class: str, expected: str) -> None:
    assert _escalation_edge(edge, reason_class) == expected


def test_escalation_edge_unrecognized_edge_passes_through_for_judgment() -> None:
    assert _escalation_edge("some_other_edge", "judgment") == "some_other_edge"


def test_escalation_edge_unrecognized_edge_passes_through_for_mechanical() -> None:
    assert _escalation_edge("some_other_edge", "mechanical") == "some_other_edge"


def test_escalation_edge_invalid_reason_class_raises_value_error() -> None:
    with pytest.raises(ValueError, match=r"invalid escalation reason_class: 'bogus'"):
        _escalation_edge("escalated", "bogus")


def test_escalation_edge_invalid_reason_class_error_message_matches_state_py() -> None:
    with pytest.raises(ValueError) as excinfo:
        _escalation_edge("escalated", "not-a-real-class")
    assert str(excinfo.value) == "invalid escalation reason_class: 'not-a-real-class'"


def test_escalation_label_escalated_is_human_needed() -> None:
    labels = LabelConfig()
    assert _escalation_label(labels, "escalated") == labels.human_needed


def test_escalation_label_operator_queued_is_operator_queue() -> None:
    labels = LabelConfig()
    assert _escalation_label(labels, "operator_queued") == labels.operator_queue


def test_escalation_label_redispatch_escalated_is_human_needed() -> None:
    labels = LabelConfig()
    assert _escalation_label(labels, "redispatch_escalated") == labels.human_needed


def test_escalation_label_redispatch_operator_queued_is_operator_queue() -> None:
    labels = LabelConfig()
    assert _escalation_label(labels, "redispatch_operator_queued") == labels.operator_queue


def test_escalation_label_blocked_is_human_needed() -> None:
    labels = LabelConfig()
    assert _escalation_label(labels, "blocked") == labels.human_needed


_LABEL_MATRIX = [
    ("escalated", "mechanical", "operator_queue"),
    ("escalated", "judgment", "human_needed"),
    ("redispatch_escalated", "mechanical", "operator_queue"),
    ("redispatch_escalated", "judgment", "human_needed"),
    ("blocked", "mechanical", "human_needed"),
    ("blocked", "judgment", "human_needed"),
]


@pytest.mark.parametrize("edge,reason_class,label_attr", _LABEL_MATRIX)
def test_escalation_edge_and_label_compose_to_the_expected_label(
    edge: str, reason_class: str, label_attr: str
) -> None:
    labels = LabelConfig()
    resolved_edge = _escalation_edge(edge, reason_class)
    assert _escalation_label(labels, resolved_edge) == getattr(labels, label_attr)


def test_repair_reason_class_none_entry_defaults_to_judgment() -> None:
    assert _repair_reason_class(None) == "judgment"


def test_repair_reason_class_missing_reason_class_defaults_to_judgment() -> None:
    assert _repair_reason_class({}) == "judgment"


def test_repair_reason_class_invalid_stored_value_defaults_to_judgment() -> None:
    assert _repair_reason_class({"reason_class": "not-a-real-class"}) == "judgment"


def test_repair_reason_class_mechanical_is_preserved() -> None:
    assert _repair_reason_class({"reason_class": "mechanical"}) == "mechanical"


def test_repair_reason_class_judgment_is_preserved() -> None:
    assert _repair_reason_class({"reason_class": "judgment"}) == "judgment"


def test_repair_reason_class_deescalation_cap_notified_overrides_to_judgment() -> None:
    entry = {
        "reason_class": "mechanical",
        "deescalation_cap_notified_at": "2026-08-01T00:00:00+00:00",
    }
    assert _repair_reason_class(entry) == "judgment"
