"""Tests for the cloud-session footer matcher, scan, lane and config switch (#3609)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from charlie_work.cloud_session_footer_scan import EVENT_KIND, scan_cloud_session_footers
from charlie_work.cloud_session_footer_text import FOOTER_LINE, strip_cloud_session_footer
from charlie_work.orchestration import cloud_session_footer as lane
from charlie_work.state import load_state, save_state
from charlie_work.write_gate import WriteGate


def with_footer(text: str, *, newline: str = "\n") -> str:
    return text + newline + newline + "---" + newline + FOOTER_LINE + newline


class FooterGitHub:
    """In-memory gh double with per-surface edit recording and failure switches."""

    def __init__(self) -> None:
        self.publishes_pull_requests = True
        self.issue_rows: list[dict[str, Any]] = []
        self.pr_rows: list[dict[str, Any]] = []
        self.issue_views: dict[int, dict[str, Any]] = {}
        self.pr_views: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, Any]] = []
        self.issue_body_edits: list[tuple[int, str]] = []
        self.pr_body_edits: list[tuple[int, str]] = []
        self.comment_edits: list[tuple[str, str]] = []
        self.fail_issue_body_edit = False
        self.fail_comment_edit_ids: set[str] = set()

    def issue_list(self, labels: Any = None, state: Any = None) -> list[dict[str, Any]]:
        self.calls.append(("issue_list", state))
        return [dict(row) for row in self.issue_rows]

    def pr_list(self) -> list[dict[str, Any]]:
        self.calls.append(("pr_list", None))
        return [dict(row) for row in self.pr_rows]

    def issue_view(self, number: int, *, fields: str | None = None) -> dict[str, Any]:
        self.calls.append(("issue_view", number, fields))
        return dict(self.issue_views[number])

    def pr_view(self, number: int, *, fields: str | None = None) -> dict[str, Any]:
        self.calls.append(("pr_view", number, fields))
        return dict(self.pr_views[number])

    def edit_issue_body(self, number: int, body: str) -> bool:
        self.calls.append(("edit_issue_body", number))
        if self.fail_issue_body_edit:
            return False
        self.issue_body_edits.append((number, body))
        self.issue_views[number]["body"] = body
        return True

    def pr_edit(self, number: int, body_file: Path) -> None:
        self.calls.append(("pr_edit", number))
        body = body_file.read_text(encoding="utf-8")
        self.pr_body_edits.append((number, body))
        self.pr_views[number]["body"] = body

    def edit_issue_comment(self, comment_id: str, body: str) -> bool:
        self.calls.append(("edit_issue_comment", comment_id))
        if comment_id in self.fail_comment_edit_ids:
            return False
        self.comment_edits.append((comment_id, body))
        return True


def make_app(tmp_path: Path, gh: FooterGitHub, *, strip: bool = True) -> SimpleNamespace:
    state_file = tmp_path / "state.json"
    save_state(state_file, load_state(state_file))
    write_gate = WriteGate(dry_run=False, state_path=state_file, repo=tmp_path.name)
    app = SimpleNamespace(
        gh=gh,
        dry_run=False,
        repo_root=tmp_path,
        config=SimpleNamespace(cloud=SimpleNamespace(strip_session_footer=strip)),
        paths=SimpleNamespace(state_file=state_file),
        write_gate=write_gate,
    )

    def record_event(state: dict[str, Any], kind: str, payload: dict[str, Any], **kw: Any):
        return write_gate.record_event(state, kind, payload, **kw)

    app._record_event = record_event
    return app


def run_scan(app: SimpleNamespace) -> None:
    scan_cloud_session_footers(app, state_file=app.paths.state_file)


def events(app: SimpleNamespace) -> list[dict[str, Any]]:
    return load_state(app.paths.state_file).get("events", [])


# ---------------------------------------------------------------------------
# Matcher acceptance cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(with_footer("hello"), "hello\n", id="lf"),
        pytest.param(with_footer("hello", newline="\r\n"), "hello\r\n", id="crlf"),
        pytest.param(
            "hello\n  \n---  \n" + FOOTER_LINE + " \t\n  \n",
            "hello\n",
            id="trailing-whitespace",
        ),
        pytest.param("hello\n\n---\n" + FOOTER_LINE, "hello\n", id="no-final-newline"),
    ],
)
def test_footer_matcher_matching_shapes(body: str, expected: str | None) -> None:
    assert strip_cloud_session_footer(body) == expected


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("plain body\n", id="absent"),
        pytest.param(with_footer("hello") + "afterwards\n", id="middle"),
        pytest.param("\n\n---\n" + FOOTER_LINE + "\n", id="body-only-tail"),
        pytest.param("content ends in a break\n\n---\n", id="dash-break-without-footer"),
        pytest.param("hello\n\n---\n" + FOOTER_LINE + "\nnot-whitespace", id="text-after-tail"),
    ],
)
def test_footer_matcher_non_matching_shapes(body: str) -> None:
    assert strip_cloud_session_footer(body) is None


# ---------------------------------------------------------------------------
# Scan behavior
# ---------------------------------------------------------------------------


def seed_all_surfaces(gh: FooterGitHub) -> None:
    gh.issue_rows = [{"number": 1, "updatedAt": "2026-01-01T00:00:00Z"}]
    gh.pr_rows = [{"number": 2, "updatedAt": "2026-01-01T00:00:01Z"}]
    gh.issue_views[1] = {
        "number": 1,
        "state": "OPEN",
        "viewerDidAuthor": True,
        "body": with_footer("issue body"),
        "comments": [
            {
                "id": "IC_issue_own",
                "viewerDidAuthor": True,
                "body": with_footer("issue comment"),
            },
            {
                "id": "IC_issue_other",
                "viewerDidAuthor": False,
                "body": with_footer("someone else"),
            },
        ],
    }
    gh.pr_views[2] = {
        "number": 2,
        "state": "OPEN",
        "viewerDidAuthor": True,
        "body": with_footer("pr body"),
        "comments": [
            {"id": "IC_pr_own", "viewerDidAuthor": True, "body": with_footer("pr comment")},
            {"id": "IC_pr_other", "viewerDidAuthor": False, "body": with_footer("reviewer")},
        ],
    }


def test_scan_strips_issue_pr_body_and_conversation_comment_footers(tmp_path: Path) -> None:
    gh = FooterGitHub()
    seed_all_surfaces(gh)
    app = make_app(tmp_path, gh)

    run_scan(app)

    assert gh.issue_body_edits == [(1, "issue body\n")]
    assert gh.pr_body_edits == [(2, "pr body\n")]
    assert gh.comment_edits == [("IC_issue_own", "issue comment\n"), ("IC_pr_own", "pr comment\n")]
    assert not list(tmp_path.glob(".cloud-footer-pr-*.md"))

    kinds = [e for e in events(app) if e["kind"] == EVENT_KIND]
    assert [e["payload"]["item_kind"] for e in kinds] == [
        "issue_body",
        "issue_comment",
        "pr_body",
        "pr_comment",
    ]
    assert all(e["payload"]["repo"] == tmp_path.name for e in kinds)
    assert kinds[1]["payload"]["comment_id"] == "IC_issue_own"
    assert kinds[3]["payload"]["comment_id"] == "IC_pr_own"

    cursor = load_state(app.paths.state_file)["cloud_session_footer_strip"]["items"]
    assert cursor == {"issue:1": "2026-01-01T00:00:00Z", "pr:2": "2026-01-01T00:00:01Z"}


def test_scan_never_edits_text_github_reports_as_another_author(tmp_path: Path) -> None:
    gh = FooterGitHub()
    gh.issue_rows = [{"number": 1, "updatedAt": "2026-01-01T00:00:00Z"}]
    gh.issue_views[1] = {
        "number": 1,
        "state": "OPEN",
        "viewerDidAuthor": False,
        "body": with_footer("operator text"),
        "comments": [
            {"id": "IC_other", "viewerDidAuthor": False, "body": with_footer("operator comment")}
        ],
    }
    app = make_app(tmp_path, gh)

    run_scan(app)

    assert gh.issue_body_edits == []
    assert gh.comment_edits == []
    assert events(app) == []
    assert load_state(app.paths.state_file)["cloud_session_footer_strip"]["items"] == {
        "issue:1": "2026-01-01T00:00:00Z"
    }


def test_second_pass_is_idle_until_an_item_updated_at_moves(tmp_path: Path) -> None:
    gh = FooterGitHub()
    seed_all_surfaces(gh)
    app = make_app(tmp_path, gh)
    run_scan(app)
    event_count = len(events(app))
    gh.calls.clear()

    run_scan(app)

    assert not [call for call in gh.calls if call[0] == "issue_view"]
    assert not [call for call in gh.calls if call[0] == "pr_view"]
    assert not [name for name, _ in gh.calls if name.startswith("edit_") or name == "pr_edit"]
    assert len(events(app)) == event_count

    gh.calls.clear()
    gh.issue_rows[0]["updatedAt"] = "2026-01-01T00:00:02Z"
    run_scan(app)

    assert [call for call in gh.calls if call[0] == "issue_view"]
    assert not [call for call in gh.calls if call[0] == "pr_view"]


def test_failed_edit_does_not_raise_and_is_retried_on_a_later_pass(tmp_path: Path) -> None:
    gh = FooterGitHub()
    gh.issue_rows = [{"number": 1, "updatedAt": "2026-01-01T00:00:00Z"}]
    gh.issue_views[1] = {
        "number": 1,
        "state": "OPEN",
        "viewerDidAuthor": True,
        "body": "no footer",
        "comments": [{"id": "IC_fail", "viewerDidAuthor": True, "body": with_footer("comment")}],
    }
    gh.fail_comment_edit_ids.add("IC_fail")
    app = make_app(tmp_path, gh)

    lane._maybe_strip_cloud_session_footers(app)

    assert gh.comment_edits == []
    assert events(app) == []
    assert load_state(app.paths.state_file)["cloud_session_footer_strip"]["items"] == {}

    gh.fail_comment_edit_ids.clear()
    lane._maybe_strip_cloud_session_footers(app)

    assert gh.comment_edits == [("IC_fail", "comment\n")]
    assert load_state(app.paths.state_file)["cloud_session_footer_strip"]["items"] == {
        "issue:1": "2026-01-01T00:00:00Z"
    }


def test_config_switch_off_makes_no_scan_reads_and_no_edits(tmp_path: Path) -> None:
    gh = FooterGitHub()
    seed_all_surfaces(gh)
    app = make_app(tmp_path, gh, strip=False)

    lane._maybe_strip_cloud_session_footers(app)

    assert gh.calls == []
    assert gh.issue_body_edits == []
    assert gh.pr_body_edits == []
    assert gh.comment_edits == []
    assert events(app) == []


# ---------------------------------------------------------------------------
# GraphQL shape the scan relies on
# ---------------------------------------------------------------------------


def test_issue_and_pr_views_request_viewer_authorship_and_pr_comments() -> None:
    from charlie_work.cloud_session_footer_scan import (
        ISSUE_FOOTER_VIEW_FIELDS,
        PR_FOOTER_VIEW_FIELDS,
    )
    from charlie_work.github_transport import gh_json_fields as fields

    issue_document = fields.document_for("issue", ISSUE_FOOTER_VIEW_FIELDS, "view")
    pr_document = fields.document_for("pr", PR_FOOTER_VIEW_FIELDS, "view")

    assert "viewerDidAuthor" in issue_document
    assert "viewerDidAuthor" in pr_document
    assert "comments(first:100" in issue_document
    assert "comments(first:100" in pr_document


def test_pr_view_normalizes_top_level_and_comment_authorship() -> None:
    from charlie_work.github_transport import gh_json_fields as fields

    node = {
        "viewerDidAuthor": True,
        "comments": {
            "nodes": [
                {
                    "id": "IC_node",
                    "author": {"login": "octo"},
                    "authorAssociation": "MEMBER",
                    "body": "body",
                    "createdAt": "2026-01-01T00:00:00Z",
                    "includesCreatedEdit": False,
                    "isMinimized": False,
                    "minimizedReason": None,
                    "url": "https://example.test/comment",
                    "viewerDidAuthor": True,
                    "reactionGroups": [],
                }
            ],
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        },
    }

    normalized = fields.normalize_node("pr", node, "viewerDidAuthor,comments")

    assert normalized["viewerDidAuthor"] is True
    assert normalized["comments"][0]["id"] == "IC_node"
    assert normalized["comments"][0]["viewerDidAuthor"] is True
