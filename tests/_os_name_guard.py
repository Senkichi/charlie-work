from __future__ import annotations

import os
from collections.abc import Generator
from typing import Any

import pytest

PLUGIN_NAME = "_os_name_guard"
HOST_OS_NAME = os.name
ENFORCED = HOST_OS_NAME == "nt"


def restore_host_os_name() -> str | None:
    live = os.name
    if live == HOST_OS_NAME:
        return None
    os.name = HOST_OS_NAME
    return live


def foreign_name_message(nodeid: str, phase: str, live: str) -> str:
    return (
        f"{nodeid} left os.name == {live!r} (host: {HOST_OS_NAME!r}) in force at the end of "
        f"its {phase} phase. A patch of the process-global os.name that outlives the test "
        "body breaks pathlib and coverage's context switch (issue #3010). Bound it to the "
        "code under test with `with monkeypatch.context() as patched: "
        "patched.setattr(os, 'name', ...)`."
    )


def _fail_if_foreign(nodeid: str, phase: str) -> None:
    live = restore_host_os_name()
    if live is not None:
        pytest.fail(foreign_name_message(nodeid, phase, live), pytrace=False)


def _guarded_phase(nodeid: str, phase: str) -> Generator[None, Any, Any]:
    if not ENFORCED:
        return (yield)
    try:
        result = yield
    except BaseException:
        restore_host_os_name()
        raise
    _fail_if_foreign(nodeid, phase)
    return result


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None, Any, Any]:
    return (yield from _guarded_phase(item.nodeid, "setup"))


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, Any, Any]:
    return (yield from _guarded_phase(item.nodeid, "call"))
