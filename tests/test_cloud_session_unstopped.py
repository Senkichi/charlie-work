"""A session whose stop was not delivered stays recorded, and its branches stay until it is."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _cloud_watch_rig import BLOCKED, BRANCH, FakeDriver, Rig

from charlie_work.cloud_session import aux_branch, bootstrap, state, watch

MAX_MINUTES = 10.0
POLL_SECONDS = 60.0
PROMPT_A1 = "fleet-prompt/issue-7-a1"
OUTCOME_A1 = "fleet-outcome/issue-7-a1"
UNSETTLED = {
    "push_succeeded": True,
    "head_sha": "0" * 40,
    "pr_title": "fix: the thing",
    "pr_body": "Fixes #7",
    "tests": {"command": "pytest", "passed": 3, "failed": 0},
}


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def _record(started_at: str, *, session_id: str = "session_old") -> state.CloudSessionState:
    return state.CloudSessionState(
        attempt=1,
        session_id=session_id,
        url="https://x/old",
        prompt_branch=PROMPT_A1,
        outcome_branch=OUTCOME_A1,
        started_at=started_at,
    )


def _started(minutes_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


def _save(rig: Rig, record: state.CloudSessionState) -> Path:
    path = state.state_path(rig.sessions, 7)
    state.save(path, record)
    return path


def _run(rig: Rig, driver: FakeDriver, on_sleep=None) -> int:
    return rig.run(driver, on_sleep, max_session_minutes=MAX_MINUTES, poll_seconds=POLL_SECONDS)


def test_a_relaunch_refuses_while_the_earlier_session_may_still_run(rig: Rig) -> None:
    earlier = _record(_started(MAX_MINUTES - 2))
    path = _save(rig, earlier)
    driver = FakeDriver(delivers=False)

    assert _run(rig, driver) == watch.EXIT_START_FAILED

    assert driver.started == []
    assert driver.sent == [("session_old", bootstrap.STOP_TEXT)]
    assert rig.log[-1].startswith(watch.MARK_UNAVAILABLE)
    assert "session_old" in rig.log[-1]
    assert state.load(path) == earlier
    assert rig.remote_branches() == {"main"}


def test_a_refusal_leaves_the_record_for_the_next_release(rig: Rig) -> None:
    path = _save(rig, _record(_started(1)))
    assert _run(rig, FakeDriver(delivers=False)) == watch.EXIT_START_FAILED

    delivered = FakeDriver()
    released = watch.release_session(
        rig.sessions, 7, rig.worktree, delivered, env={}, log=rig.log.append
    )

    assert released is not None and released.finished
    assert delivered.sent == [("session_old", bootstrap.STOP_TEXT)]
    saved = state.load(path)
    assert saved is not None and saved.finished


def test_a_start_time_that_cannot_be_read_counts_as_recent(rig: Rig) -> None:
    path = _save(rig, _record("not a time"))
    driver = FakeDriver(delivers=False)

    assert _run(rig, driver) == watch.EXIT_START_FAILED

    assert driver.started == []
    saved = state.load(path)
    assert saved is not None and not saved.finished


def test_a_relaunch_abandons_an_earlier_session_older_than_the_wait_bound(rig: Rig) -> None:
    older_than_the_bound = MAX_MINUTES + POLL_SECONDS / 60 + 5
    path = _save(rig, _record(_started(older_than_the_bound)))
    aux_branch.push_file_branch(rig.worktree, OUTCOME_A1, "worker-outcome.json", "{}")
    driver = FakeDriver(delivers=False)

    code = _run(rig, driver, lambda: rig.session_reports(BLOCKED, attempt=2))

    assert code == watch.EXIT_OK
    abandoned = [line for line in rig.log if "abandoned" in line]
    assert len(abandoned) == 1 and "session_old" in abandoned[0]
    assert driver.started[0][2] == "fleet-issue-7-a2"
    saved = state.load(path)
    assert saved is not None and saved.attempt == 2 and saved.session_id == "session_new"
    assert rig.remote_branches() == {"main", BRANCH}


def test_a_relaunch_that_stops_the_earlier_session_starts_at_any_age(rig: Rig) -> None:
    _save(rig, _record(_started(1)))
    driver = FakeDriver()

    assert _run(rig, driver, lambda: rig.session_reports(BLOCKED, attempt=2)) == watch.EXIT_OK

    assert driver.sent[0] == ("session_old", bootstrap.STOP_TEXT)
    assert driver.started[0][2] == "fleet-issue-7-a2"


def test_a_timeout_with_an_undelivered_stop_keeps_the_outcome_branch(rig: Rig) -> None:
    driver = FakeDriver(delivers=False)

    assert (
        rig.run(
            driver,
            lambda: rig.session_reports(UNSETTLED),
            max_session_minutes=2.0,
            poll_seconds=POLL_SECONDS,
        )
        == watch.EXIT_TIMEOUT
    )

    assert OUTCOME_A1 in rig.remote_branches()
    assert PROMPT_A1 not in rig.remote_branches()
    saved = state.load(state.state_path(rig.sessions, 7))
    assert saved is not None and not saved.finished

    delivered = FakeDriver()
    released = watch.release_session(
        rig.sessions, 7, rig.worktree, delivered, env={}, log=rig.log.append
    )

    assert released is not None and released.finished
    assert rig.remote_branches() == {"main", BRANCH}


def test_a_release_with_an_undelivered_stop_removes_only_the_prompt_branch(rig: Rig) -> None:
    path = _save(rig, _record(_started(1)))
    aux_branch.push_file_branch(rig.worktree, PROMPT_A1, "worker-prompt.md", "p")
    aux_branch.push_file_branch(rig.worktree, OUTCOME_A1, "worker-outcome.json", "{}")

    lost = watch.release_session(
        rig.sessions, 7, rig.worktree, FakeDriver(delivers=False), env={}, log=rig.log.append
    )

    assert lost is not None and not lost.finished
    assert rig.remote_branches() == {"main", OUTCOME_A1}
    saved = state.load(path)
    assert saved is not None and not saved.finished

    delivered = watch.release_session(
        rig.sessions, 7, rig.worktree, FakeDriver(), env={}, log=rig.log.append
    )

    assert delivered is not None and delivered.finished
    assert rig.remote_branches() == {"main"}
