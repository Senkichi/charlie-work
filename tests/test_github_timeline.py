"""Contract tests for the Timeline capability."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from _fake_transport import FakeAdapter, make_github, ok

from charlie_work.github_transport.outcome import Outcome
from charlie_work.github_transport.request import Request


def _labeled_event(number: int, moment: datetime) -> dict[str, object]:
    return {
        "id": number,
        "event": "labeled",
        "created_at": moment.isoformat().replace("+00:00", "Z"),
        "label": {"name": "collect-gate-exempt", "color": "ededed"},
    }


def test_issue_timeline_events_reads_every_page(tmp_path: Path) -> None:
    moment = datetime.now(UTC)

    def handler(request: Request) -> Outcome:
        if ("page", "2") in request.query:  # type: ignore[attr-defined]
            return ok([_labeled_event(2, moment)])
        return ok(
            [_labeled_event(1, moment)],
            headers={
                "Link": '<https://api.github.com/repos/octo/hello/issues/7/timeline?page=2>; rel="next"'
            },
        )

    github, http, _gh_adapter = make_github(tmp_path, http=FakeAdapter("http", handler=handler))

    events = github.issue_timeline_events(7)

    assert events == [_labeled_event(1, moment), _labeled_event(2, moment)]
    assert len(http.api_requests) == 2
    first = http.api_requests[0]
    assert first.method == "GET"  # type: ignore[attr-defined]
    assert first.route == "repos/octo/hello/issues/7/timeline"  # type: ignore[attr-defined]
    assert ("per_page", "100") in first.query  # type: ignore[attr-defined]


def test_issue_timeline_events_failure_is_none_not_an_empty_list(tmp_path: Path) -> None:
    github, _http, _gh_adapter = make_github(
        tmp_path,
        http=FakeAdapter("http", [ok({"message": "boom"}, status=502)]),
    )

    assert github.issue_timeline_events(7) is None
