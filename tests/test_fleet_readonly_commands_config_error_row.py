"""One repo's unparseable config is an error row, never an aborted fleet command.

``fleet status``, ``fleet review-queue`` and ``fleet operator-queue`` isolate
per-repo failures, but their handlers caught only ``RepoNotFoundError``,
``ConfigError``, ``GitHubError`` and ``OSError``. ``load_layered_config``
lets a YAML parse error out unwrapped (pinned in
``tests/test_charlie_work_load_config.py``), so one malformed
``orchestrator.config.yaml`` raised out of the whole command and hid every
other repo's report. These pins run the real loader against a temp-dir
fleet.json holding one good repo and one repo whose config is not valid YAML.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from charlie_work import cli
from charlie_work.command_result import CommandResult
from charlie_work.fleet_status import run_fleet_status

GOOD_KEY = "owner/good"
BAD_KEY = "owner/bad-yaml"
_RUNNERS = {
    "status": run_fleet_status,
    "review-queue": cli.run_fleet_review_queue,
    "operator-queue": cli.run_fleet_operator_queue,
}


def _repo(root: Path, config_text: str) -> dict[str, Any]:
    (root / ".git").mkdir(parents=True)
    (root / "docs" / "issues").mkdir(parents=True)
    (root / "orchestrator.config.yaml").write_text(config_text, encoding="utf-8")
    return {
        "repo_root": str(root),
        "config_path": str(root / "orchestrator.config.yaml"),
        "last_seen": "2026-01-01T00:00:00Z",
    }


def _fleet(tmp_path: Path) -> Path:
    good_config = yaml.safe_dump({"local_issues": {"enabled": True, "issues_dir": "docs/issues"}})
    fleet_dir = tmp_path / "fleet"
    fleet_dir.mkdir()
    repos = {
        GOOD_KEY: _repo(tmp_path / "good", good_config),
        BAD_KEY: _repo(tmp_path / "bad", "local_issues: [unclosed\n"),
    }
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )
    return fleet_dir


def _invoke(fleet_command: str, fleet_dir: Path) -> CommandResult:
    args = cli.build_parser().parse_args(["--fleet-dir", str(fleet_dir), "fleet", fleet_command])
    return _RUNNERS[fleet_command](args)


@pytest.mark.parametrize("fleet_command", sorted(_RUNNERS))
def test_unparseable_repo_config_becomes_an_error_row(tmp_path: Path, fleet_command: str) -> None:
    result = _invoke(fleet_command, _fleet(tmp_path))

    assert result.ok is False
    assert list(result.data["repos"]) == [GOOD_KEY]
    assert [row["repo_key"] for row in result.data["errors"]] == [BAD_KEY]
    assert result.data["errors"][0]["error"]


class _Interrupt(BaseException):
    """A BaseException that is not an Exception, like PassDeadlineExceeded."""


def test_fleet_status_still_forwards_a_base_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _raise(*_args: object, **_kwargs: object) -> None:
        raise _Interrupt

    monkeypatch.setattr("charlie_work.registered_repos.load_layered_config", _raise)

    with pytest.raises(_Interrupt):
        _invoke("status", _fleet(tmp_path))
