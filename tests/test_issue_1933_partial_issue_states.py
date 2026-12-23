from __future__ import annotations

import json
from pathlib import Path

import pytest
from _fake_transport import (
    FakeAdapter,
    FakeTransport,
    graphql_ok,
    graphql_variables,
    make_github,
    ok,
)

from charlie_work.github import GitHub, GitHubError
from charlie_work.github_capabilities._outcome import to_run_result
from charlie_work.github_capabilities.issues import Issues
from charlie_work.github_transport.outcome import Response, parse_graphql_errors


def _graphql_response(body: dict, *, status: int = 200) -> Response:
    errors = parse_graphql_errors(body.get("errors"))
    return Response(status, (), json.dumps(body), "http", graphql_errors=errors)


def _serve_graphql(gh: GitHub, outcome) -> FakeTransport:
    transport = FakeTransport(lambda request: outcome)
    object.__setattr__(gh, "_transport_v2", transport)
    return transport


def _route_issue_view_through(monkeypatch: pytest.MonkeyPatch, fake_run) -> None:
    def issue_view(self, number: int) -> dict:
        return fake_run(self, ["issue", "view", str(number)])

    monkeypatch.setattr(Issues, "issue_view", issue_view)


def _partial_body(*, resolved: dict[str, dict], unresolved: list[int]) -> dict:
    repo = dict(resolved)
    errors = []
    for number in unresolved:
        repo[f"s_{number}"] = None
        errors.append(
            {
                "message": f"Could not resolve to an Issue with the number of {number}.",
                "path": ["repository", f"s_{number}"],
            }
        )
    return {"data": {"repository": repo}, "errors": errors}


def test_graphql_error_response_body_reaches_stdout(monkeypatch, tmp_path: Path) -> None:
    body = _partial_body(resolved={"s_1": {"number": 1, "state": "OPEN"}}, unresolved=[361])
    outcome = _graphql_response(body)

    result = to_run_result(outcome, json_output=False, command="gh api graphql")

    assert result.ok is False
    assert result.stderr.startswith("GraphQL: Could not resolve to an Issue")
    parsed = json.loads(result.stdout)
    assert parsed["data"]["repository"]["s_1"] == {"number": 1, "state": "OPEN"}
    assert parsed["data"]["repository"]["s_361"] is None


def test_graphql_issue_states_omits_unresolved_numbers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh = GitHub(tmp_path)
    gh._list_cache[("_repo_owner_name",)] = ("o", "r")
    body = _partial_body(
        resolved={
            "s_1": {"number": 1, "state": "OPEN"},
            "s_2": {"number": 2, "state": "CLOSED"},
        },
        unresolved=[361],
    )

    _serve_graphql(gh, _graphql_response(body))
    assert gh._graphql_issue_states([1, 2, 361]) == {1: True, 2: False}


def test_graphql_issue_states_still_raises_without_usable_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh = GitHub(tmp_path)
    gh._list_cache[("_repo_owner_name",)] = ("o", "r")

    _serve_graphql(gh, Response(502, (), "Bad Gateway", "http"))
    with pytest.raises(GitHubError):
        gh._graphql_issue_states([1])


def test_are_issues_open_per_issue_fallback_covers_only_unresolved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh = GitHub(tmp_path)
    gh._list_cache[("_repo_owner_name",)] = ("o", "r")
    body = _partial_body(
        resolved={
            "s_1": {"number": 1, "state": "OPEN"},
            "s_2": {"number": 2, "state": "CLOSED"},
        },
        unresolved=[361],
    )
    issue_view_calls: list[int] = []

    _serve_graphql(gh, _graphql_response(body))

    def fake_run(self, args, *, json_output=False, allow_failure=False, long_call=False):
        assert args[:2] == ["issue", "view"]
        number = int(args[2])
        issue_view_calls.append(number)
        return {"number": number, "state": "OPEN"}

    _route_issue_view_through(monkeypatch, fake_run)

    assert gh.are_issues_open([1, 2, 361]) == {1, 361}
    assert issue_view_calls == [361]
    assert gh._list_cache[("issue_open", 361)] is True
    assert gh._list_cache[("issue_open", 2)] is False


def test_are_issues_open_full_fallback_when_batch_yields_no_data(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh = GitHub(tmp_path)
    gh._list_cache[("_repo_owner_name",)] = ("o", "r")
    issue_view_calls: list[int] = []

    _serve_graphql(gh, Response(502, (), "HTTP 502", "http"))

    def fake_run(self, args, *, json_output=False, allow_failure=False, long_call=False):
        assert args[:2] == ["issue", "view"]
        number = int(args[2])
        issue_view_calls.append(number)
        return {"number": number, "state": "OPEN" if number != 2 else "CLOSED"}

    _route_issue_view_through(monkeypatch, fake_run)

    assert gh.are_issues_open([1, 2, 3]) == {1, 3}
    assert sorted(issue_view_calls) == [1, 2, 3]


def test_are_issues_open_emits_telemetry_for_partial_batch_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from charlie_work.github_capabilities import issues as issues_module

    gh = GitHub(tmp_path)
    unresolved_numbers = [361]
    events: list[tuple[str, dict]] = []

    def fake_log_event(state_path, kind, payload, **kwargs):
        events.append((kind, payload))

    def fake_run(self, args, *, json_output=False, allow_failure=False, long_call=False):
        return {"number": int(args[2]), "state": "CLOSED"}

    def answer(request):
        return _graphql_response(
            _partial_body(
                resolved={"s_1": {"number": 1, "state": "OPEN"}},
                unresolved=unresolved_numbers,
            )
        )

    object.__setattr__(gh, "_transport_v2", FakeTransport(answer))

    def new_pass() -> None:
        gh._list_cache.clear()
        gh._list_cache[("_repo_owner_name",)] = ("o", "r")

    _route_issue_view_through(monkeypatch, fake_run)
    monkeypatch.setattr(issues_module, "log_event", fake_log_event)

    new_pass()
    assert gh.are_issues_open([1, 361]) == {1}
    partial = [p for k, p in events if k == "github_issue_state_partial_fallback"]
    assert partial == [{"unresolved": [361], "requested": 2}]

    new_pass()
    assert gh.are_issues_open([1, 361]) == {1}
    partial = [p for k, p in events if k == "github_issue_state_partial_fallback"]
    assert partial == [{"unresolved": [361], "requested": 2}]

    new_pass()
    unresolved_numbers.append(400)
    assert gh.are_issues_open([1, 361, 400]) == {1}
    partial = [p for k, p in events if k == "github_issue_state_partial_fallback"]
    assert partial == [
        {"unresolved": [361], "requested": 2},
        {"unresolved": [361, 400], "requested": 3},
    ]


def _telemetry_harness(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from charlie_work.github_capabilities import issues as issues_module

    gh = GitHub(tmp_path)
    knobs = {
        "resolvable": {1: True, 7: True, 8: True, 9: True},
        "batch_broken": False,
        "view_states": {1: "OPEN"},
    }
    issue_view_calls: list[int] = []
    events: list[tuple[str, dict]] = []

    def fake_log_event(state_path, kind, payload, **kwargs):
        events.append((kind, payload))

    def fake_states(self, issue_numbers):
        if knobs["batch_broken"]:
            raise GitHubError("batched state query failed")
        resolvable: dict[int, bool] = knobs["resolvable"]
        return {n: resolvable[n] for n in issue_numbers if n in resolvable}

    def fake_run(self, args, *, json_output=False, allow_failure=False, long_call=False):
        assert args[:2] == ["issue", "view"]
        number = int(args[2])
        issue_view_calls.append(number)
        return {"number": number, "state": knobs["view_states"].get(number, "CLOSED")}

    def new_pass() -> None:
        gh._list_cache.clear()
        gh._list_cache[("_repo_owner_name",)] = ("o", "r")

    monkeypatch.setattr(GitHub, "_graphql_issue_states", fake_states)
    _route_issue_view_through(monkeypatch, fake_run)
    monkeypatch.setattr(issues_module, "log_event", fake_log_event)
    new_pass()
    return gh, knobs, issue_view_calls, events, new_pass


def _partial_events(events: list[tuple[str, dict]]) -> list[dict]:
    return [p for k, p in events if k == "github_issue_state_partial_fallback"]


def test_unrelated_clean_batch_cannot_clear_reported_numbers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh, knobs, _calls, events, new_pass = _telemetry_harness(monkeypatch, tmp_path)

    for _ in range(4):
        new_pass()
        assert gh.are_issues_open([1, 361]) == {1}
        assert gh.are_issues_open([7, 8, 9]) == {7, 8, 9}

    assert _partial_events(events) == [{"unresolved": [361], "requested": 2}]


def test_cached_stale_number_plus_new_number_keeps_single_edge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh, knobs, _calls, events, new_pass = _telemetry_harness(monkeypatch, tmp_path)

    for _ in range(4):
        new_pass()
        assert gh.are_issues_open([1, 361]) == {1}
        assert gh.are_issues_open([361, 8]) == {8}

    assert _partial_events(events) == [{"unresolved": [361], "requested": 2}]


def test_resolved_then_restale_number_fires_fresh_edge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh, knobs, _calls, events, new_pass = _telemetry_harness(monkeypatch, tmp_path)
    resolvable: dict[int, bool] = knobs["resolvable"]

    assert gh.are_issues_open([1, 361]) == {1}
    assert _partial_events(events) == [{"unresolved": [361], "requested": 2}]

    resolvable[361] = True
    new_pass()
    assert gh.are_issues_open([1, 361]) == {1, 361}
    assert _partial_events(events) == [{"unresolved": [361], "requested": 2}]

    del resolvable[361]
    new_pass()
    assert gh.are_issues_open([1, 361]) == {1}
    assert _partial_events(events) == [
        {"unresolved": [361], "requested": 2},
        {"unresolved": [361], "requested": 2},
    ]


def test_whole_batch_failure_neither_emits_nor_disturbs_tracked_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    gh, knobs, issue_view_calls, events, new_pass = _telemetry_harness(monkeypatch, tmp_path)

    assert gh.are_issues_open([1, 361]) == {1}
    assert _partial_events(events) == [{"unresolved": [361], "requested": 2}]
    assert issue_view_calls == [361]

    knobs["batch_broken"] = True
    new_pass()
    assert gh.are_issues_open([1, 361]) == {1}
    assert sorted(issue_view_calls[1:]) == [1, 361]
    assert _partial_events(events) == [{"unresolved": [361], "requested": 2}]

    knobs["batch_broken"] = False
    new_pass()
    assert gh.are_issues_open([1, 361]) == {1}
    assert _partial_events(events) == [{"unresolved": [361], "requested": 2}]


def test_are_issues_open_end_to_end_over_http_transport(tmp_path: Path) -> None:
    body = _partial_body(resolved={"s_1": {"number": 1, "state": "OPEN"}}, unresolved=[361])
    replies = [
        ok(body),
        graphql_ok({"repository": {"issueOrPullRequest": {"number": 361, "state": "OPEN"}}}),
    ]
    gh, http, _ = make_github(tmp_path, http=FakeAdapter("http", replies))

    assert gh.are_issues_open([1, 361]) == {1, 361}
    batch, view = http.api_requests
    assert "s_361" in batch.document
    assert graphql_variables(view)["number"] == 361


def test_fleet_lifecycle_persistent_blocker_never_emits_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from charlie_work.github_capabilities.circuit_breaker_transport import (
        circuit_breaker_state_path,
    )
    from charlie_work.instrumentation import query_events

    def fake_states(self, issue_numbers):
        return {n: True for n in issue_numbers if n != 361}

    def fake_run(self, args, *, json_output=False, allow_failure=False, long_call=False):
        assert args[:2] == ["issue", "view"]
        return {"number": int(args[2]), "state": "CLOSED"}

    monkeypatch.setattr(GitHub, "_graphql_issue_states", fake_states)
    _route_issue_view_through(monkeypatch, fake_run)

    state_path = circuit_breaker_state_path(None, tmp_path)
    passes = 4
    for _ in range(passes):
        gh = GitHub(tmp_path)
        assert gh.are_issues_open([1, 361]) == {1}

    emitted = query_events(state_path, kind="github_issue_state_partial_fallback")
    assert passes > 1
    assert len(emitted) == 1
    assert emitted[0]["payload"] == {"unresolved": [361], "requested": 2}
    assert all(e["level"] == "info" for e in emitted)
    assert not query_events(
        state_path, kind="github_issue_state_partial_fallback", level="warning"
    )
