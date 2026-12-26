from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from charlie_work import host as host_pkg
from charlie_work.host.fakes import FakeProcessProbe


@contextmanager
def host_probe(
    monkeypatch: pytest.MonkeyPatch, alive: bool, pid: int = 99999
) -> Iterator[FakeProcessProbe]:
    probe = FakeProcessProbe({pid: None} if alive else {})
    prev = host_pkg.current()
    monkeypatch.setattr(host_pkg, "_ACTIVE", dataclasses.replace(prev, probe=probe))
    try:
        yield probe
    finally:
        host_pkg._ACTIVE = prev


@pytest.fixture(autouse=True)
def _no_real_foreman_pass_child(monkeypatch: pytest.MonkeyPatch) -> None:
    from charlie_work.host.fakes import FakeForemanPassLauncher

    monkeypatch.setattr(
        host_pkg.REAL.foreman_pass_launch,
        "launch",
        FakeForemanPassLauncher().launch,
    )
