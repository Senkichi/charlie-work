from __future__ import annotations

from typing import Any

import pytest

import charlie_work.github_delegation as _github_delegation
from charlie_work.github_capabilities import Comments
from charlie_work.github_capabilities._base import CapabilityCollaborator


class _RecordingOwner:
    def __init__(self) -> None:
        object.__setattr__(self, "accessed", [])

    def __getattribute__(self, name: str) -> Any:
        if name != "accessed":
            object.__getattribute__(self, "accessed").append(name)
        return object.__getattribute__(self, name)


class _StubOwner:
    def __init__(self) -> None:
        self.some_attr = "owner-value"

    def ping(self) -> str:
        return "ran"


def test_dunder_lookup_raises_without_forwarding_to_owner() -> None:
    owner = _RecordingOwner()
    collab = CapabilityCollaborator(owner)

    with pytest.raises(AttributeError):
        getattr(collab, "__missing_dunder__")

    assert owner.accessed == [], (
        f"dunder lookup must never reach the owner; recorded accesses: {owner.accessed}"
    )


def test_missing_owner_raises_clean_attribute_error_for_arbitrary_name() -> None:
    collab = object.__new__(Comments)

    with pytest.raises(AttributeError) as exc_info:
        collab.some_missing_attr

    assert "some_missing_attr" in str(exc_info.value)


def test_missing_owner_raises_clean_attribute_error_for_owner_itself() -> None:
    collab = object.__new__(Comments)

    with pytest.raises(AttributeError) as exc_info:
        collab._owner

    assert "_owner" in str(exc_info.value)


def test_forwards_method_and_data_attribute_to_owner() -> None:
    owner = _StubOwner()
    collab = CapabilityCollaborator(owner)

    assert collab.ping() == "ran"
    assert collab.some_attr == "owner-value"


def test_missing_on_both_forwards_and_raises_owners_attribute_error() -> None:
    owner = _StubOwner()
    collab = CapabilityCollaborator(owner)

    with pytest.raises(AttributeError) as exc_info:
        collab.totally_missing_name

    message = str(exc_info.value)
    assert "totally_missing_name" in message
    assert type(owner).__name__ in message


def test_build_routes_raises_valueerror_on_name_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CollabOne(CapabilityCollaborator):
        def dup(self) -> None: ...

    class _CollabTwo(CapabilityCollaborator):
        def dup(self) -> None: ...

    monkeypatch.setattr(
        _github_delegation,
        "_COLLABORATORS",
        (("_one", _CollabOne), ("_two", _CollabTwo)),
    )

    with pytest.raises(ValueError) as exc_info:
        _github_delegation._build_routes()

    assert "dup" in str(exc_info.value)


def test_build_routes_positive_control_disjoint_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CollabFoo(CapabilityCollaborator):
        def foo(self) -> None: ...

    class _CollabBar(CapabilityCollaborator):
        def bar(self) -> None: ...

    monkeypatch.setattr(
        _github_delegation,
        "_COLLABORATORS",
        (("_foo", _CollabFoo), ("_bar", _CollabBar)),
    )

    routes, signature_source = _github_delegation._build_routes()

    assert routes == {"foo": "_foo", "bar": "_bar"}
    assert set(signature_source) == {"foo", "bar"}
