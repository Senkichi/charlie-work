from __future__ import annotations

from typing import Any

from charlie_work.ci_findings import _annotation_to_required_change, _required_changes_from_checks


def test_annotation_to_required_change_full_annotation() -> None:
    entry = _annotation_to_required_change(
        "Lint",
        {
            "path": "src/charlie_work/workflow.py",
            "start_line": 42,
            "message": "line too long (100 > 99)",
            "annotation_level": "failure",
        },
    )
    assert entry == "Lint: src/charlie_work/workflow.py:42 — line too long (100 > 99)"


def test_annotation_to_required_change_no_message_returns_none() -> None:
    assert (
        _annotation_to_required_change(
            "Lint", {"path": "src/foo.py", "start_line": 1, "annotation_level": "failure"}
        )
        is None
    )
    assert (
        _annotation_to_required_change(
            "Lint", {"path": "src/foo.py", "message": "", "annotation_level": "failure"}
        )
        is None
    )


def test_annotation_to_required_change_non_failure_level_returns_none() -> None:
    warning = {
        "path": ".github",
        "start_line": 2,
        "message": "Node.js 20 is deprecated. ... actions/checkout@v4",
        "annotation_level": "warning",
    }
    notice = {
        "path": "src/foo.py",
        "start_line": 1,
        "message": "consider using X",
        "annotation_level": "notice",
    }
    missing_level = {"path": "src/foo.py", "start_line": 1, "message": "boom"}
    null_level = {
        "path": "src/foo.py",
        "start_line": 1,
        "message": "boom",
        "annotation_level": None,
    }
    assert _annotation_to_required_change("Lint", warning) is None
    assert _annotation_to_required_change("Lint", notice) is None
    assert _annotation_to_required_change("Lint", missing_level) is None
    assert _annotation_to_required_change("Lint", null_level) is None


def test_annotation_to_required_change_missing_path_falls_back_to_message_only() -> None:
    entry = _annotation_to_required_change(
        "Tests", {"message": "process exited with code 1", "annotation_level": "failure"}
    )
    assert entry == "Tests: process exited with code 1"


def test_annotation_to_required_change_path_without_line() -> None:
    entry = _annotation_to_required_change(
        "Lint",
        {"path": "src/foo.py", "message": "file-level issue", "annotation_level": "failure"},
    )
    assert entry == "Lint: src/foo.py — file-level issue"


def test_annotation_to_required_change_non_dict_returns_none() -> None:
    assert _annotation_to_required_change("Lint", "not a dict") is None  # type: ignore[arg-type]


def test_required_changes_from_checks_aggregates_annotations_for_failing_check() -> None:
    checks = [
        {"name": "Lint", "state": "FAILURE", "databaseId": 111},
        {"name": "Tests", "state": "SUCCESS", "databaseId": 222},
    ]
    annotations_by_id = {
        111: [
            {
                "path": "src/foo.py",
                "start_line": 10,
                "message": "E501 line too long",
                "annotation_level": "failure",
            },
            {
                "path": "src/bar.py",
                "start_line": 20,
                "message": "F401 unused import",
                "annotation_level": "failure",
            },
        ],
    }
    required_changes = _required_changes_from_checks(
        checks, ("Lint",), lambda check_run_id: annotations_by_id.get(check_run_id, [])
    )
    assert required_changes == [
        "Lint: src/foo.py:10 — E501 line too long",
        "Lint: src/bar.py:20 — F401 unused import",
    ]


def test_required_changes_from_checks_skips_passing_run_of_failed_name() -> None:
    fetched_ids: list[int] = []

    def fetch(check_run_id: int) -> list[dict[str, Any]]:
        fetched_ids.append(check_run_id)
        return (
            [{"path": "x.py", "start_line": 1, "message": "boom", "annotation_level": "failure"}]
            if check_run_id == 2
            else []
        )

    checks = [
        {"name": "Tests", "state": "SUCCESS", "databaseId": 1},
        {"name": "Tests", "state": "FAILURE", "databaseId": 2},
    ]
    required_changes = _required_changes_from_checks(checks, ("Tests",), fetch)
    assert fetched_ids == [2]
    assert required_changes == ["Tests: x.py:1 — boom"]


def test_required_changes_from_checks_no_databaseid_degrades_to_empty() -> None:
    checks = [{"name": "Lint", "state": "FAILURE", "databaseId": None}]
    called = False

    def fetch(check_run_id: int) -> list[dict[str, Any]]:
        nonlocal called
        called = True
        return []

    assert _required_changes_from_checks(checks, ("Lint",), fetch) == []
    assert called is False


def test_required_changes_from_checks_no_databaseid_falls_back_to_link() -> None:
    checks = [
        {
            "name": "Lint",
            "state": "FAILURE",
            "databaseId": None,
            "link": "https://example.com/status/lint",
        }
    ]
    called = False

    def fetch(check_run_id: int) -> list[dict[str, Any]]:
        nonlocal called
        called = True
        return []

    result = _required_changes_from_checks(checks, ("Lint",), fetch)
    assert result == [
        "Lint: no per-line annotations available from GitHub; "
        "inspect the failing run at https://example.com/status/lint",
    ]
    assert called is False


def test_required_changes_from_checks_zero_annotations_degrades_to_empty() -> None:
    checks = [{"name": "Lint", "state": "FAILURE", "databaseId": 5}]
    assert _required_changes_from_checks(checks, ("Lint",), lambda _id: []) == []


def test_required_changes_from_checks_zero_annotations_falls_back_to_link() -> None:
    checks = [
        {
            "name": "Lint",
            "state": "FAILURE",
            "databaseId": 5,
            "link": "https://github.com/o/r/actions/runs/1/jobs/5",
        }
    ]
    result = _required_changes_from_checks(checks, ("Lint",), lambda _id: [])
    assert result == [
        "Lint: no per-line annotations available from GitHub; "
        "inspect the failing run at https://github.com/o/r/actions/runs/1/jobs/5",
    ]


def test_required_changes_from_checks_no_checks_available_degrades_to_empty() -> None:
    assert _required_changes_from_checks(None, ("Lint",), lambda _id: []) == []


def test_required_changes_from_checks_no_failed_names_degrades_to_empty() -> None:
    checks = [{"name": "Lint", "state": "FAILURE", "databaseId": 5}]
    assert _required_changes_from_checks(checks, (), lambda _id: [{"message": "x"}]) == []


def test_required_changes_from_checks_filters_warning_level_annotations() -> None:
    checks = [{"name": "Lint", "state": "FAILURE", "databaseId": 111}]
    annotations = [
        {
            "path": ".github",
            "start_line": 2,
            "message": "Node.js 20 is deprecated. ... actions/checkout@v4",
            "annotation_level": "warning",
        },
        {
            "path": "src/foo.py",
            "start_line": 10,
            "message": "E501 line too long",
            "annotation_level": "failure",
        },
    ]
    required_changes = _required_changes_from_checks(checks, ("Lint",), lambda _id: annotations)
    assert required_changes == ["Lint: src/foo.py:10 — E501 line too long"]


def test_required_changes_from_checks_appends_link_alongside_failure_annotations() -> None:
    checks = [
        {
            "name": "Lint",
            "state": "FAILURE",
            "databaseId": 111,
            "link": "https://github.com/o/r/actions/runs/92297706625",
        }
    ]
    annotations = [
        {
            "path": ".github",
            "start_line": 2,
            "message": "Node.js 20 is deprecated. ... actions/checkout@v4",
            "annotation_level": "warning",
        },
        {
            "path": ".github",
            "start_line": 14,
            "message": "Process completed with exit code 1.",
            "annotation_level": "failure",
        },
    ]
    required_changes = _required_changes_from_checks(checks, ("Lint",), lambda _id: annotations)
    assert required_changes == [
        "Lint: .github:14 — Process completed with exit code 1.",
        "Lint: failing run — https://github.com/o/r/actions/runs/92297706625",
    ]


def test_required_changes_from_checks_link_fallback_fires_for_contentless_failure_only() -> None:
    checks = [
        {
            "name": "Lint",
            "state": "FAILURE",
            "databaseId": 111,
            "link": "https://github.com/o/r/actions/runs/1",
        }
    ]
    annotations = [
        {
            "path": ".github",
            "start_line": 2,
            "message": "Node.js 20 is deprecated. ... actions/checkout@v4",
            "annotation_level": "warning",
        },
    ]
    required_changes = _required_changes_from_checks(checks, ("Lint",), lambda _id: annotations)
    assert required_changes == [
        "Lint: no per-line annotations available from GitHub; "
        "inspect the failing run at https://github.com/o/r/actions/runs/1",
    ]
