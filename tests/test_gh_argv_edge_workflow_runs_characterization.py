"""Caller-and-wire characterization pins for Workflow-run argv call sites.

These tests sit above ``GitHub.run``: every arrangement drives the production
caller over a real ``GitHub`` client whose HTTP transport is scripted. The
assertions name caller outcomes, REST routes, and spend-ledger capabilities
rather than argv, so later units can replace the transport spelling underneath.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import charlie_work.fleet_registry as fleet_registry
import charlie_work.pr_body_closing_autofix as pr_body_closing_autofix
from _fake_transport import FakeAdapter, make_github, ok, sent
from charlie_work.aggregate_job_heal import _rerun_failed_jobs
from charlie_work.fleet_registry import count_fleet_runners
from charlie_work.github import cancel_superseded_runs
from charlie_work.github_transport.capability import resolve_capability
from charlie_work.github_transport.outcome import Outcome
from charlie_work.github_transport.request import Request
from charlie_work.main_ci_reclaim import MainCiReclaimResult, reclaim_superseded_main_ci_runs
from charlie_work.pr_body_closing_autofix import (
    AutofixOutcome,
    AutofixResult,
    ClosingReferenceScan,
    autofix_closing_keyword_pr_body,
)
from charlie_work.workflow import _actions_job_log_text

REPO = "repos/{owner}/{repo}"
RERUN_7 = f"{REPO}/actions/runs/7/rerun-failed-jobs"
RERUN_8 = f"{REPO}/actions/runs/8/rerun-failed-jobs"
WORKFLOWS = f"{REPO}/actions/workflows"
CI_RUNS = f"{REPO}/actions/workflows/ci.yml/runs"
WORKFLOW_55_RUNS = f"{REPO}/actions/workflows/55/runs"
RUN_11 = f"{REPO}/actions/runs/11"
RUN_11_CANCEL = f"{REPO}/actions/runs/11/cancel"
RUNNERS = f"{REPO}/actions/runners"
JOB_9_LOGS = f"{REPO}/actions/jobs/9/logs"

AnswerMap = Mapping[tuple[str, str], Outcome]


def _wire_route(request: Request) -> str:
    route = getattr(request, "route", "")
    return route.replace("repos/octo/hello/", "repos/{owner}/{repo}/")


def _scripted_github(
    repo_root: Path,
    answers: AnswerMap,
    *,
    dry_run: bool = False,
    runtime: object | None = None,
) -> tuple[Any, FakeAdapter, list[str]]:
    capabilities: list[str] = []

    def handler(request: Request) -> Outcome:
        capabilities.append(resolve_capability(request))
        key = (getattr(request, "method", ""), _wire_route(request))
        if key not in answers:
            raise AssertionError(f"unscripted request: {key}")
        return answers[key]

    http = FakeAdapter("http", handler=handler)
    github, adapter, _ = make_github(repo_root, http=http, dry_run=dry_run, runtime=runtime)
    return github, adapter, capabilities


def _wire(http: FakeAdapter) -> list[tuple[str, str]]:
    return [(method, route) for method, route, _body in sent(http)]


def _capability_rows(http: FakeAdapter, capabilities: list[str]) -> list[tuple[str, str, str]]:
    assert len(capabilities) == len(http.api_requests)
    return [
        (getattr(request, "method", ""), _wire_route(request), capability)
        for request, capability in zip(http.api_requests, capabilities, strict=True)
    ]


def _error(status: int, message: str) -> Outcome:
    return ok({"message": message}, status=status)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _build_reclaim_repo(tmp_path: Path) -> tuple[Path, str, str, str]:
    origin = tmp_path / "origin"
    repo_root = tmp_path / "repo"
    origin.mkdir()
    _git(origin, "init", "--initial-branch=main")
    _git(origin, "config", "user.email", "test@example.test")
    _git(origin, "config", "user.name", "Test User")
    shas: list[str] = []
    for number in (1, 2, 3):
        _git(origin, "commit", "--allow-empty", "-m", f"c{number}")
        shas.append(_git(origin, "rev-parse", "HEAD").stdout.strip())
    _git(tmp_path, "clone", str(origin), str(repo_root))
    _git(repo_root, "config", "user.email", "test@example.test")
    _git(repo_root, "config", "user.name", "Test User")
    return repo_root, shas[0], shas[1], shas[2]


@dataclass(frozen=True)
class ReclaimProbe:
    result: MainCiReclaimResult
    http: FakeAdapter
    capabilities: list[str]
    c1: str
    c3: str
    created_at: str


def _reclaim_probe(
    tmp_path: Path,
    *,
    fresh: Outcome | None = None,
    cancel: Outcome | None = None,
    dry_run: bool = False,
) -> ReclaimProbe:
    repo_root, c1, _c2, c3 = _build_reclaim_repo(tmp_path)
    created_at = datetime.now(timezone.utc).isoformat()
    answers = {
        ("GET", f"{REPO}/commits/main"): ok({"sha": c3}),
        ("GET", CI_RUNS): ok(
            {
                "workflow_runs": [
                    {
                        "id": 11,
                        "head_sha": c1,
                        "status": "queued",
                        "created_at": created_at,
                    },
                    {
                        "id": 12,
                        "head_sha": c3,
                        "status": "queued",
                        "created_at": created_at,
                    },
                ]
            }
        ),
        ("GET", RUN_11): fresh if fresh is not None else ok({"status": "queued"}),
        ("POST", RUN_11_CANCEL): cancel if cancel is not None else ok({}, status=202),
    }
    github, http, capabilities = _scripted_github(repo_root, answers, dry_run=dry_run)
    result = reclaim_superseded_main_ci_runs(github, repo_root)
    return ReclaimProbe(result, http, capabilities, c1, c3, created_at)


def _cancel_probe(
    tmp_path: Path, *, dry_run: bool = False, list_failure: bool = False
) -> tuple[dict[str, Any], FakeAdapter, list[str]]:
    workflow = {"id": 55, "name": "CI", "path": ".github/workflows/ci.yml", "state": "active"}
    runs = [
        {
            "id": run_id,
            "status": "queued",
            "created_at": f"2026-01-0{day}T00:00:00Z",
            "head_branch": "main",
        }
        for run_id, day in ((1, 1), (2, 2), (3, 3))
    ]
    if list_failure:
        failure = _error(422, "Server Error")
        answers: dict[tuple[str, str], Outcome] = {
            ("GET", WORKFLOWS): failure,
            ("GET", WORKFLOW_55_RUNS): failure,
            ("POST", f"{REPO}/actions/runs/2/cancel"): failure,
            ("POST", f"{REPO}/actions/runs/1/cancel"): failure,
        }
    else:
        answers = {
            ("GET", WORKFLOWS): ok({"total_count": 1, "workflows": [workflow]}),
            ("GET", WORKFLOW_55_RUNS): ok({"total_count": 3, "workflow_runs": runs}),
            ("POST", f"{REPO}/actions/runs/2/cancel"): _error(409, "Cannot cancel"),
            ("POST", f"{REPO}/actions/runs/1/cancel"): ok({}, status=202),
        }
    github, http, capabilities = _scripted_github(tmp_path, answers, dry_run=dry_run)
    result = cancel_superseded_runs(github, "main", "CI")
    return result, http, capabilities


def _autofix_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: AnswerMap,
    *,
    dry_run: bool = False,
) -> tuple[AutofixResult, FakeAdapter]:
    github, http, _capabilities = _scripted_github(tmp_path, answers, dry_run=dry_run)
    scan = ClosingReferenceScan(intended=5, body="", body_findings=(), commit_findings=())
    monkeypatch.setattr(
        pr_body_closing_autofix,
        "scan_pr_closing_references",
        lambda *_args, **_kwargs: scan,
    )
    result = autofix_closing_keyword_pr_body(
        github,
        pr_number=3,
        issue_number=5,
        run_ids=[7, 8],
        branch_prefix="agent/",
        body_path=tmp_path / "body.md",
        rerun_already_running=lambda error: "already running" in error,
    )
    return result, http


def _job_log_probe(tmp_path: Path, reply: Outcome) -> tuple[str | None, FakeAdapter, list[str]]:
    github, http, capabilities = _scripted_github(tmp_path, {("GET", JOB_9_LOGS): reply})
    return _actions_job_log_text(github, 9), http, capabilities


def _count_fleet_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: Outcome
) -> tuple[tuple[int, int, list[str]], FakeAdapter, list[str]]:
    repo_root = tmp_path / "repo1"
    repo_root.mkdir()
    (repo_root / ".git").mkdir()
    registry = {
        "repos": {
            "owner/repo1": {
                "repo_root": str(repo_root),
                "config_path": str(repo_root / "orchestrator.config.yaml"),
            }
        }
    }
    answers = {("GET", RUNNERS): reply}
    constructed: dict[str, Any] = {}

    def construct_github(*, repo_root: Path, runtime: object | None = None) -> Any:
        github, http, capabilities = _scripted_github(repo_root, answers, runtime=runtime)
        constructed["http"] = http
        constructed["capabilities"] = capabilities
        return github

    monkeypatch.setattr(fleet_registry, "_load_registry", lambda _path: registry)
    monkeypatch.setattr(fleet_registry, "GitHub", construct_github)
    result = count_fleet_runners(str(tmp_path / "fleet"))
    return result, constructed["http"], constructed["capabilities"]


@pytest.mark.parametrize(
    ("status", "message", "expected"),
    [
        (201, None, (True, None)),
        (
            403,
            "This workflow run cannot be retried",
            (False, "gh: This workflow run cannot be retried (HTTP 403)"),
        ),
    ],
    ids=["accepted", "refused"],
)
def test_rerun_failed_jobs_result_and_wire(
    tmp_path: Path, status: int, message: str | None, expected: tuple[bool, str | None]
) -> None:
    reply = ok({}, status=status) if message is None else _error(status, message)
    github, http, _capabilities = _scripted_github(tmp_path, {("POST", RERUN_7): reply})

    assert _rerun_failed_jobs(github, 7) == expected
    assert sent(http) == [("POST", RERUN_7, None)]


def test_rerun_failed_jobs_dry_run_counts_as_accepted(tmp_path: Path) -> None:
    github, http, _capabilities = _scripted_github(tmp_path, {}, dry_run=True)

    assert _rerun_failed_jobs(github, 7) == (True, None)
    assert http.calls == []


@pytest.mark.parametrize(
    ("message", "dry_run", "expected_outcome", "expected_reason"),
    [
        (None, False, AutofixOutcome.FIXED, ""),
        (
            "This workflow is already running",
            False,
            AutofixOutcome.HELD,
            "gh: This workflow is already running (HTTP 403)",
        ),
        (
            "Resource not accessible by integration",
            False,
            AutofixOutcome.FAILED,
            "rerun_failed: gh: Resource not accessible by integration (HTTP 403)",
        ),
        (None, True, AutofixOutcome.FIXED, ""),
    ],
    ids=["both-triggered", "already-running", "refused", "dry-run"],
)
def test_autofix_closing_keyword_rerun_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str | None,
    dry_run: bool,
    expected_outcome: AutofixOutcome,
    expected_reason: str,
) -> None:
    if dry_run:
        answers: dict[tuple[str, str], Outcome] = {}
    else:
        reply = ok({}, status=201) if message is None else _error(403, message or "")
        answers = {("POST", RERUN_7): reply, ("POST", RERUN_8): reply}

    result, http = _autofix_probe(tmp_path, monkeypatch, answers, dry_run=dry_run)

    assert result.outcome is expected_outcome
    if expected_outcome is AutofixOutcome.FAILED:
        assert result.reason.startswith(expected_reason)
    else:
        assert result.reason == expected_reason
    if expected_outcome is AutofixOutcome.FIXED:
        assert result.run_ids == (7, 8)
    if dry_run:
        assert http.calls == []
    else:
        assert sent(http) == [("POST", RERUN_7, None), ("POST", RERUN_8, None)]


def test_cancel_superseded_runs_keeps_newest_and_hides_refusal_text(tmp_path: Path) -> None:
    result, http, _capabilities = _cancel_probe(tmp_path)

    assert result == {
        "total_queued": 3,
        "kept": 1,
        "cancelled": 1,
        "cancelled_run_ids": [1],
        "errors": ["Failed to cancel run 2"],
    }
    assert _wire(http) == [
        ("GET", WORKFLOWS),
        ("GET", WORKFLOW_55_RUNS),
        ("POST", f"{REPO}/actions/runs/2/cancel"),
        ("POST", f"{REPO}/actions/runs/1/cancel"),
    ]


def test_cancel_superseded_runs_dry_run_counts_both_cancels(tmp_path: Path) -> None:
    result, http, _capabilities = _cancel_probe(tmp_path, dry_run=True)

    assert result["cancelled"] == 2
    assert result["cancelled_run_ids"] == [2, 1]
    assert result["errors"] == []
    assert "POST" not in [method for method, _route in _wire(http)]


def test_cancel_superseded_runs_list_failure_is_an_error_value(tmp_path: Path) -> None:
    result, http, _capabilities = _cancel_probe(tmp_path, list_failure=True)

    assert result["total_queued"] == 0
    assert result["cancelled"] == 0
    assert len(result["errors"]) == 1
    assert result["errors"][0].startswith("Expected list from gh run list")
    assert "gh: Server Error (HTTP 422)" in result["errors"][0]
    assert _wire(http) == [("GET", WORKFLOWS)]


def test_reclaim_cancels_only_the_ancestor_run(tmp_path: Path) -> None:
    probe = _reclaim_probe(tmp_path)

    assert probe.result.ok is True
    assert [run.run_id for run in probe.result.cancelled] == [11]
    assert probe.result.cancel_errors == ()
    assert _wire(probe.http) == [
        ("GET", f"{REPO}/commits/main"),
        ("GET", CI_RUNS),
        ("GET", RUN_11),
        ("POST", RUN_11_CANCEL),
    ]
    assert all("/runs/12" not in route for _method, route in _wire(probe.http))


def test_reclaim_cancel_refusal_reaches_the_result(tmp_path: Path) -> None:
    probe = _reclaim_probe(
        tmp_path,
        cancel=_error(409, "Cannot cancel a workflow run that is completed."),
    )

    assert probe.result.cancelled == ()
    assert probe.result.cancel_errors == (
        "run 11: gh: Cannot cancel a workflow run that is completed. (HTTP 409)",
    )


def test_reclaim_dry_run_counts_the_cancel_without_posting(tmp_path: Path) -> None:
    probe = _reclaim_probe(tmp_path, dry_run=True)

    assert [run.run_id for run in probe.result.cancelled] == [11]
    assert "POST" not in [method for method, _route in _wire(probe.http)]


@pytest.mark.parametrize("fresh_kind", ["in_progress", "missing"])
def test_reclaim_stale_listing_never_cancels(tmp_path: Path, fresh_kind: str) -> None:
    fresh = (
        ok({"status": "in_progress"}) if fresh_kind == "in_progress" else _error(404, "Not Found")
    )
    probe = _reclaim_probe(tmp_path, fresh=fresh)

    assert probe.result.skipped_started_before_cancel == 1
    assert probe.result.cancelled == ()
    assert "POST" not in [method for method, _route in _wire(probe.http)]


def test_reclaim_list_request_today(tmp_path: Path) -> None:
    probe = _reclaim_probe(tmp_path)

    requests = [request for request in probe.http.api_requests if _wire_route(request) == CI_RUNS]
    assert len(requests) == 1
    request = requests[0]
    assert getattr(request, "method") == "GET"
    assert set(request.query) == {
        ("branch", "main"),
        ("event", "push"),
        ("per_page", "30"),
        ("exclude_pull_requests", "true"),
    }
    assert len(request.query) == 4
    assert probe.result.cancelled[0].run_id == 11
    assert probe.result.cancelled[0].head_sha == probe.c1
    assert probe.result.cancelled[0].created_at == probe.created_at


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (ok("line1\nCOLLECT-GATE-EXEMPTION v1 {}\n"), "line1\nCOLLECT-GATE-EXEMPTION v1 {}"),
        (_error(404, "Not Found"), None),
    ],
    ids=["text", "missing"],
)
def test_actions_job_log_text_read(tmp_path: Path, reply: Outcome, expected: str | None) -> None:
    value, http, _capabilities = _job_log_probe(tmp_path, reply)

    assert value == expected
    assert _wire(http) == [("GET", JOB_9_LOGS)]
    assert http.api_requests[0].follow_redirect is True


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            ok({"total_count": 2, "runners": [{"busy": False}, {"busy": True}]}),
            (2, 1, []),
        ),
        (_error(404, "Not Found"), (0, 0, ["owner/repo1"])),
    ],
    ids=["counted", "repo-skipped"],
)
def test_count_fleet_runners_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply: Outcome,
    expected: tuple[int, int, list[str]],
) -> None:
    result, http, _capabilities = _count_fleet_probe(tmp_path, monkeypatch, reply)

    assert result == expected
    assert _wire(http) == [("GET", RUNNERS)]


@pytest.mark.parametrize(
    "case",
    [
        "rerun-post",
        "cancel-superseded-cancel-post",
        "reclaim-cancel-post",
        "cancel-superseded-list-gets",
        "reclaim-list-and-reread-gets",
        "job-log-get",
        "fleet-runners-get",
    ],
)
def test_spend_label_today(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    if case == "rerun-post":
        github, http, capabilities = _scripted_github(
            tmp_path, {("POST", RERUN_7): ok({}, status=201)}
        )
        assert _rerun_failed_jobs(github, 7) == (True, None)
    elif case in {"cancel-superseded-cancel-post", "cancel-superseded-list-gets"}:
        _result, http, capabilities = _cancel_probe(tmp_path)
    elif case in {"reclaim-cancel-post", "reclaim-list-and-reread-gets"}:
        probe = _reclaim_probe(tmp_path)
        http = probe.http
        capabilities = probe.capabilities
    elif case == "job-log-get":
        _value, http, capabilities = _job_log_probe(tmp_path, ok("log\n"))
    else:
        reply = ok({"total_count": 2, "runners": [{"busy": False}, {"busy": True}]})
        _result, http, capabilities = _count_fleet_probe(tmp_path, monkeypatch, reply)

    rows = _capability_rows(http, capabilities)
    if case == "rerun-post":
        assert [capability for _method, _route, capability in rows] == ["workflow_runs"]
    elif case == "cancel-superseded-cancel-post":
        assert [
            capability
            for method, route, capability in rows
            if method == "POST" and route.endswith("/cancel")
        ] == ["workflow_runs", "workflow_runs"]
    elif case == "reclaim-cancel-post":
        assert [
            capability
            for method, route, capability in rows
            if method == "POST" and route.endswith("/cancel")
        ] == ["workflow_runs"]
    elif case == "cancel-superseded-list-gets":
        assert [(route, capability) for method, route, capability in rows if method == "GET"] == [
            (WORKFLOWS, "workflow_runs"),
            (WORKFLOW_55_RUNS, "workflow_runs"),
        ]
    elif case == "reclaim-list-and-reread-gets":
        assert [
            (route, capability)
            for _method, route, capability in rows
            if route in {CI_RUNS, RUN_11}
        ] == [(CI_RUNS, "workflow_runs"), (RUN_11, "workflow_runs")]
    elif case == "job-log-get":
        assert [(route, capability) for _method, route, capability in rows] == [
            (JOB_9_LOGS, "workflow_runs")
        ]
    else:
        assert [(route, capability) for _method, route, capability in rows] == [
            (RUNNERS, "workflow_runs")
        ]
