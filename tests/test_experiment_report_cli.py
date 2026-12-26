from __future__ import annotations

import json
from pathlib import Path

import pytest

from _cli_fixtures import _FakeGitHub, _make_repo
from _experiment_report_fixtures import (
    KEY,
    _repo_with_db,
    _state_dir_snapshot,
    _state_path,
)
from charlie_work import cli, instrumentation


def test_help_describes_read_only() -> None:
    import argparse

    parser = cli.build_parser()
    subs = next(
        action for action in parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    sub = subs.choices["experiment-report"]
    assert "read-only" in (sub.description or "").lower()
    pseudo = next(a for a in subs._choices_actions if a.dest == "experiment-report")
    assert "read-only" in (pseudo.help or "").lower()


def test_missing_events_db_fails_without_creating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)
    repo = _make_repo(tmp_path)
    state_path = _state_path(repo)
    before = state_path.read_bytes()

    rc = cli.main(["--repo", str(repo), "experiment-report", "--experiment", "review_effort"])

    assert rc == 1
    assert state_path.read_bytes() == before
    assert not (state_path.parent / "events.db").exists()


def test_report_performs_no_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, state_path = _repo_with_db(tmp_path, monkeypatch)
    instrumentation.close_db(state_path)
    before = _state_dir_snapshot(state_path)

    rc = cli.main(["--repo", str(repo), "experiment-report", "--experiment", "review_effort"])

    assert rc == 0
    out = capsys.readouterr().out
    assert 'arm "deep"' in out or '"deep"' in out
    assert "stopping rule" in out
    instrumentation.close_db(state_path)
    assert _state_dir_snapshot(state_path) == before


def test_command_reads_state_prs_for_merge_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)
    repo = _make_repo(tmp_path)
    state_path = _state_path(repo)
    instrumentation.log_event(
        state_path,
        "record_review",
        {
            "pr_number": 7,
            "issue_number": 1,
            "decision": "approved",
            "session_metrics": {KEY: "deep"},
        },
    )
    data = json.loads(state_path.read_text(encoding="utf-8"))
    data["prs"]["7"] = {
        "status": "merged",
        "merged_at": "2026-08-04T00:00:00Z",
        "issue_number": 1,
    }
    state_path.write_text(json.dumps(data), encoding="utf-8")
    instrumentation.close_db(state_path)
    before = _state_dir_snapshot(state_path)

    rc = cli.main(["--repo", str(repo), "experiment-report", "--experiment", "review_effort"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "merge events observed for 0 of 1 state-merged PRs" in out
    instrumentation.close_db(state_path)
    assert _state_dir_snapshot(state_path) == before


def test_unmigrated_events_jsonl_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, state_path = _repo_with_db(tmp_path, monkeypatch)
    instrumentation.close_db(state_path)
    jsonl = state_path.parent / "events.jsonl"
    jsonl.write_text(
        '{"ts": "2026-08-01T00:00:00Z", "kind": "record_review", "payload": {}}\n',
        encoding="utf-8",
    )
    db_bytes = (state_path.parent / "events.db").read_bytes()
    jsonl_bytes = jsonl.read_bytes()

    rc = cli.main(["--repo", str(repo), "experiment-report", "--experiment", "review_effort"])

    assert rc == 1
    assert "refusing" in capsys.readouterr().out
    assert (state_path.parent / "events.db").read_bytes() == db_bytes
    assert jsonl.read_bytes() == jsonl_bytes


def test_exclude_window_flag_reaches_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, state_path = _repo_with_db(tmp_path, monkeypatch)
    instrumentation.close_db(state_path)

    rc = cli.main(
        [
            "--repo",
            str(repo),
            "experiment-report",
            "--experiment",
            "review_effort",
            "--exclude-window",
            "2000-01-01T00:00:00Z",
            "2100-01-01T00:00:00Z",
        ]
    )
    assert rc == 0
    assert "NO DATA" in capsys.readouterr().out

    rc = cli.main(
        [
            "--repo",
            str(repo),
            "experiment-report",
            "--experiment",
            "review_effort",
            "--exclude-window",
            "2000-01-01T00:00:00Z",
            "2000-01-02T00:00:00Z",
        ]
    )
    assert rc == 0
    assert 'arm "deep"' in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra_args", "needle"),
    [
        (["--since", "not-a-timestamp"], "not an ISO-8601 timestamp"),
        (["--until", "garbage"], "not an ISO-8601 timestamp"),
        (
            ["--since", "2026-08-10T00:00:00Z", "--until", "2026-08-01T00:00:00Z"],
            "is after --until",
        ),
        (
            [
                "--exclude-window",
                "2026-08-10T00:00:00Z",
                "2026-08-01T00:00:00Z",
            ],
            "is after end",
        ),
        (["--min-prs-per-arm", "0"], "must be a positive integer"),
        (["--min-prs-per-arm", "-3"], "must be a positive integer"),
    ],
)
def test_cli_window_and_min_prs_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
    needle: str,
) -> None:
    repo, state_path = _repo_with_db(tmp_path, monkeypatch)
    instrumentation.close_db(state_path)

    rc = cli.main(
        [
            "--repo",
            str(repo),
            "experiment-report",
            "--experiment",
            "review_effort",
            *extra_args,
        ]
    )

    assert rc == 1
    assert needle in capsys.readouterr().out


def test_json_flag_emits_structured_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "GitHub", _FakeGitHub)
    repo = _make_repo(tmp_path)
    state_path = _state_path(repo)
    instrumentation.log_event(
        state_path,
        "record_review",
        {
            "pr_number": 1,
            "issue_number": 1,
            "decision": "request_changes",
            "session_metrics": {KEY: "deep"},
        },
    )

    rc = cli.main(
        [
            "--repo",
            str(repo),
            "experiment-report",
            "--experiment",
            "review_effort",
            "--json",
        ]
    )

    assert rc == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["ok"] is True
    data = parsed["data"]
    assert data["metrics_key"] == KEY
    assert data["arms"] == ["deep"]
    assert data["metrics"]["first_round_request_changes_rate"]["per_arm"]["deep"]["rate"] == 1.0
