"""The watcher refuses to publish a worker prompt on a public repo unless config allows it."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import pytest
from _cloud_watch_rig import BLOCKED, FakeDriver, Rig

from charlie_work.cloud_session import state, visibility, watch
from charlie_work.subprocess_runner import RunResult


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


class _RecordingRunner:
    def __init__(self, result: RunResult) -> None:
        self.result = result
        self.calls: list[tuple[list[str], dict[str, object]]] = []

    def __call__(self, command: list[str], **kwargs: object) -> RunResult:
        self.calls.append((command, kwargs))
        return self.result


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (RunResult(returncode=0, stdout='{"visibility":"PUBLIC"}\n', stderr=""), "PUBLIC"),
        (RunResult(returncode=0, stdout='{"visibility":"private"}', stderr=""), "PRIVATE"),
        (RunResult(returncode=0, stdout="not json", stderr=""), None),
        (RunResult(returncode=0, stdout='{"visibility":7}', stderr=""), None),
        (RunResult(returncode=0, stdout="[]", stderr=""), None),
        (RunResult(returncode=1, stdout="", stderr="no remote", error="exited 1"), None),
        (
            RunResult(returncode=None, stdout="", stderr="", timed_out=True, error="timed out"),
            None,
        ),
    ],
)
def test_the_lookup_reads_gh_as_a_bounded_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result: RunResult, expected: str | None
) -> None:
    runner = _RecordingRunner(result)
    monkeypatch.setattr(visibility, "run_captured", runner)
    monkeypatch.setattr(visibility, "repo_slug", lambda repo: "owner-placeholder/repo-placeholder")
    env = {"PATH": "p"}

    assert visibility.repo_visibility(tmp_path, env=env) == expected

    ((command, kwargs),) = runner.calls
    assert command == [
        "gh",
        "repo",
        "view",
        "owner-placeholder/repo-placeholder",
        "--json",
        "visibility",
    ]
    assert kwargs["cwd"] == tmp_path
    assert kwargs["base_env"] == env
    assert 0 < kwargs["timeout_seconds"] <= 60


@pytest.mark.parametrize("slug", [None, "local/some-directory"])
def test_a_repo_with_no_github_origin_has_no_visibility_and_asks_gh_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slug: str | None
) -> None:
    runner = _RecordingRunner(RunResult(returncode=0, stdout='{"visibility":"PUBLIC"}', stderr=""))
    monkeypatch.setattr(visibility, "run_captured", runner)
    monkeypatch.setattr(visibility, "repo_slug", lambda repo: slug)

    assert visibility.repo_visibility(tmp_path) is None
    assert runner.calls == []


def _lookup(answer: str | None, seen: list[Mapping[str, str]]):
    def lookup(repo: Path, env: Mapping[str, str]) -> str | None:
        seen.append(env)
        return answer

    return lookup


def _refused(rig: Rig, driver: FakeDriver) -> None:
    assert driver.started == []
    assert rig.log[-1].startswith(watch.MARK_UNAVAILABLE)
    assert rig.remote_branches() == {"main"}
    assert state.load(state.state_path(rig.sessions, 7)) is None


def test_a_public_repo_is_refused_before_anything_is_published(rig: Rig) -> None:
    driver = FakeDriver()
    seen: list[Mapping[str, str]] = []

    assert rig.run(driver, visibility=_lookup("PUBLIC", seen)) == watch.EXIT_START_FAILED

    _refused(rig, driver)
    assert "public" in rig.log[-1]
    assert "allow_public_repo" in rig.log[-1]
    assert seen == [{}]


def test_a_visibility_lookup_that_fails_is_refused_too(rig: Rig) -> None:
    driver = FakeDriver()

    assert rig.run(driver, visibility=_lookup(None, [])) == watch.EXIT_START_FAILED

    _refused(rig, driver)
    assert "visibility" in rig.log[-1]


@pytest.mark.parametrize("answer", ["PRIVATE", "INTERNAL"])
def test_a_private_repo_proceeds(rig: Rig, answer: str) -> None:
    driver = FakeDriver()

    code = rig.run(driver, lambda: rig.session_reports(BLOCKED), visibility=_lookup(answer, []))

    assert code == watch.EXIT_OK
    assert driver.started


def test_a_public_repo_proceeds_when_config_allows_it_and_is_not_even_looked_up(rig: Rig) -> None:
    driver = FakeDriver()
    seen: list[Mapping[str, str]] = []

    code = rig.run(
        driver,
        lambda: rig.session_reports(BLOCKED),
        visibility=_lookup("PUBLIC", seen),
        allow_public_repo=True,
    )

    assert code == watch.EXIT_OK
    assert driver.started
    assert seen == []


@pytest.mark.parametrize("given", ["PRIVATE", "INTERNAL"])
def test_a_visibility_given_by_the_launcher_is_used_without_a_lookup(rig: Rig, given: str) -> None:
    driver = FakeDriver()
    seen: list[Mapping[str, str]] = []

    code = rig.run(
        driver,
        lambda: rig.session_reports(BLOCKED),
        visibility=_lookup(None, seen),
        repo_visibility=given,
    )

    assert code == watch.EXIT_OK
    assert driver.started
    assert seen == []


def test_a_public_visibility_given_by_the_launcher_is_refused(rig: Rig) -> None:
    driver = FakeDriver()

    code = rig.run(driver, visibility=_lookup("PRIVATE", []), repo_visibility="PUBLIC")

    assert code == watch.EXIT_START_FAILED
    _refused(rig, driver)
    assert "public" in rig.log[-1]


def _parsed_visibility(tmp_path: Path, given: str) -> str | None:
    argv = ["--issue", "7", "--sessions-dir", str(tmp_path), "--repo-visibility", given]
    return watch.build_parser().parse_args(argv).repo_visibility


def test_a_visibility_argument_is_one_of_the_three_github_reports(tmp_path: Path) -> None:
    assert _parsed_visibility(tmp_path, "PRIVATE") == "PRIVATE"
    for given in ("", "secret", "private"):
        with pytest.raises(SystemExit):
            _parsed_visibility(tmp_path, given)


@pytest.mark.parametrize("found", ["private", "SECRET"])
def test_a_visibility_that_is_not_one_is_refused(rig: Rig, found: str) -> None:
    driver = FakeDriver()

    assert rig.run(driver, visibility=_lookup(found, [])) == watch.EXIT_START_FAILED
    _refused(rig, driver)
    assert rig.run(driver, repo_visibility=found) == watch.EXIT_START_FAILED
    _refused(rig, driver)


def test_the_flag_reaches_the_watch_config(tmp_path: Path) -> None:
    args = watch.build_parser().parse_args(
        [
            "--issue",
            "7",
            "--sessions-dir",
            str(tmp_path),
            "--branch",
            "b",
            "--prompt-path",
            str(tmp_path / "p.md"),
            "--trigger-id",
            "trigger-placeholder",
            "--fire-token-env",
            "TOKEN_ENV_PLACEHOLDER",
            "--allow-public-repo",
        ]
    )

    assert args.allow_public_repo is True
