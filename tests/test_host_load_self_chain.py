from __future__ import annotations

from charlie_work import host_load, quiesce


def _proc(
    pid: int, ppid: int, command_line: str, created: float | None = None
) -> quiesce.ProcessInfo:
    return quiesce.ProcessInfo(
        pid=pid, ppid=ppid, name="", command_line=command_line, created=created
    )


def test_pytest_tree_load_recycled_parent_does_not_exclude_strangers_suite() -> None:
    load = host_load.pytest_tree_load(
        (
            _proc(100, 1, "pytest -q", created=1_000.0),
            _proc(200, 100, "python -u -c xdist_worker", created=9_000.0),
            _proc(300, 200, "python -c caller", created=5_000.0),
        ),
        self_pid=300,
    )

    assert load == host_load.HostLoad(pytest_tree_count=1, pytest_process_count=3)


def test_pytest_tree_load_consistent_chain_still_excludes_own_suite() -> None:
    load = host_load.pytest_tree_load(
        (
            _proc(100, 1, "pytest -q", created=1_000.0),
            _proc(200, 100, "python -u -c xdist_worker", created=3_000.0),
            _proc(300, 200, "python -c test_body", created=5_000.0),
            _proc(400, 1, "pytest other/", created=2_000.0),
            _proc(401, 400, "python -u -c worker", created=2_100.0),
        ),
        self_pid=300,
    )

    assert load == host_load.HostLoad(pytest_tree_count=1, pytest_process_count=2)


def test_pytest_tree_load_unknown_stamps_keep_the_chain() -> None:
    load = host_load.pytest_tree_load(
        (
            _proc(100, 1, "pytest -q"),
            _proc(200, 100, "python -u -c xdist_worker"),
            _proc(300, 200, "python -c test_body"),
            _proc(400, 1, "pytest other/"),
        ),
        self_pid=300,
    )

    assert load == host_load.HostLoad(pytest_tree_count=1, pytest_process_count=1)
