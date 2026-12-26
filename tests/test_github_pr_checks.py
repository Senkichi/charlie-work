from __future__ import annotations

from pathlib import Path

from _fake_transport import FakeAdapter, check_run, checks_reply, graphql_failure, make_github


def test_pr_checks_injects_run_id(tmp_path: Path) -> None:
    link = "https://github.com/owner/repo/actions/runs/29525590823/job/87713099471"
    gh, _http, _ = make_github(
        tmp_path,
        http=FakeAdapter("http", [checks_reply(check_run("Tests passed", "FAILURE", link))]),
    )

    checks = gh.pr_checks(456)

    assert checks == [
        {
            "name": "Tests passed",
            "state": "FAILURE",
            "bucket": "fail",
            "link": link,
            "databaseId": 87713099471,
            "runId": 29525590823,
        }
    ]


def test_pr_checks_zero_checks_returns_empty_list_not_none(tmp_path: Path) -> None:
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", [checks_reply()]))

    assert gh.pr_checks(700) == []
    assert len(http.api_requests) == 1


def test_pr_checks_genuine_failure_returns_none(tmp_path: Path) -> None:
    reply = graphql_failure("Could not resolve to a PullRequest with the number of 700.")
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))

    assert gh.pr_checks(700) is None


def test_pr_checks_fallback_maps_transient_glitch_rollup(tmp_path: Path) -> None:
    reply = checks_reply(
        check_run("Tests", "SUCCESS", "https://github.com/owner/repo/actions/runs/111/job/222"),
        check_run("Lint", "IN_PROGRESS", "https://github.com/owner/repo/actions/runs/111/job/333"),
    )
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))

    checks = gh.pr_checks(679)

    assert [(c["name"], c["state"], c["databaseId"], c["runId"]) for c in checks] == [
        ("Tests", "SUCCESS", 222, 111),
        ("Lint", "IN_PROGRESS", 333, 111),
    ] or sorted((c["name"], c["state"], c["databaseId"], c["runId"]) for c in checks) == [
        ("Lint", "IN_PROGRESS", 333, 111),
        ("Tests", "SUCCESS", 222, 111),
    ]


def test_pr_checks_fallback_declines_non_checkrun_rollup_entry(tmp_path: Path) -> None:
    reply = checks_reply({"__typename": "StatusContext", "context": "ci/x", "state": "SUCCESS"})
    gh, _http, _ = make_github(tmp_path, http=FakeAdapter("http", [reply]))

    checks = gh.pr_checks(680)

    assert [(c["name"], c["bucket"]) for c in checks] == [("ci/x", "pass")]
