from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp
from _fakes_github import FakeGitHub


def _make_app(tmp_path: Path, fake_gh: FakeGitHub) -> OrchestratorApp:
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    paths.ensure()
    return OrchestratorApp(tmp_path, paths, config, fake_gh)


def _write(repo: Path, rel: str, lines: list[str]) -> None:
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _drifted_issue_body() -> str:
    return "The defect is at workflow.py:5000 in the loop."


def _clean_issue_body() -> str:
    return "The defect is at workflow.py:2 in the loop."


def test_dispatch_flags_drifted_citation_with_comment_and_event(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["line1", "def f():", "    pass"])
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["body"] = _drifted_issue_body()
    fake_gh.prs[0]["state"] = "CLOSED"
    app = _make_app(tmp_path, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    posted = getattr(fake_gh, "issue_comments_posted", [])
    assert len(posted) == 1
    issue_number, body = posted[0]
    assert issue_number == 123
    assert "Citation drift detected" in body
    assert "workflow.py:5000" in body
    assert "out_of_range" in body
    state = json.loads(
        (tmp_path / ".var" / "charlie-work" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["issues"]["123"]
    assert entry["citation_drift_fingerprint"]
    assert "citation_drift_flagged_at" in entry


def test_dispatch_does_not_flag_clean_citations(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["line1", "def f():", "    pass"])
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["body"] = _clean_issue_body()
    fake_gh.prs[0]["state"] = "CLOSED"
    app = _make_app(tmp_path, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert getattr(fake_gh, "issue_comments_posted", []) == []
    state = json.loads(
        (tmp_path / ".var" / "charlie-work" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["issues"]["123"]
    assert entry.get("citation_drift_fingerprint") in (None, "")
    assert "citation_drift_flagged_at" not in entry


def test_dispatch_drift_flag_is_deduped_across_passes(tmp_path: Path) -> None:
    _write(tmp_path, "src/workflow.py", ["line1", "def f():", "    pass"])
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["body"] = _drifted_issue_body()
    fake_gh.prs[0]["state"] = "CLOSED"
    app = _make_app(tmp_path, fake_gh)

    app.dispatch(limit=1)
    first_count = len(getattr(fake_gh, "issue_comments_posted", []))
    assert first_count == 1

    state_path = tmp_path / ".var" / "charlie-work" / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["issues"]["123"]["status"] = "dispatch_failed"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    app.dispatch(limit=1)
    assert len(getattr(fake_gh, "issue_comments_posted", [])) == 1


def test_dispatch_drift_comment_failure_does_not_abort_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _write(tmp_path, "src/workflow.py", ["line1", "def f():", "    pass"])
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["body"] = _drifted_issue_body()
    fake_gh.prs[0]["state"] = "CLOSED"

    def _boom(number: int, body_file: Path) -> None:
        raise OSError("simulated gh issue comment failure")

    fake_gh.issue_comment = _boom  # type: ignore[method-assign]
    app = _make_app(tmp_path, fake_gh)

    with caplog.at_level(logging.WARNING, logger="charlie_work"):
        result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert any("citation drift comment post failed" in r.message for r in caplog.records)


def test_dispatch_flags_stale_prefix_citation_with_comment_and_event(
    tmp_path: Path,
) -> None:
    lines = [f"line{i}" for i in range(11)]
    lines[9] = "TARGET_MOVED_LINE"
    _write(tmp_path, "src/charlie_work/workflow.py", lines)
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["body"] = "The defect is at old_dir/workflow.py:10 in the loop."
    fake_gh.prs[0]["state"] = "CLOSED"
    app = _make_app(tmp_path, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    posted = getattr(fake_gh, "issue_comments_posted", [])
    assert len(posted) == 1
    issue_number, body = posted[0]
    assert issue_number == 123
    assert "Citation drift detected" in body
    assert "old_dir/workflow.py:10" in body
    assert "stale_prefix" in body
    assert "src/charlie_work/workflow.py" in body
    state = json.loads(
        (tmp_path / ".var" / "charlie-work" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["issues"]["123"]
    assert entry["citation_drift_fingerprint"]
    assert "citation_drift_flagged_at" in entry
    drift_events = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_citation_drift_flagged"
    ]
    assert len(drift_events) == 1
    payload = drift_events[0]["payload"]
    assert payload["issue"] == 123
    cited = payload["drifted_citations"]
    assert len(cited) == 1
    assert cited[0]["citation"] == "old_dir/workflow.py:10"
    assert cited[0]["status"] == "stale_prefix"


def test_dispatch_flags_ambiguous_basename_with_candidates(tmp_path: Path) -> None:
    _write(tmp_path, "job_finder/db/_jobs.py", ["db jobs"])
    _write(tmp_path, "job_finder/web/scheduler/_jobs.py", ["web jobs"])
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["body"] = "The defect is at _jobs.py:1 in the loop."
    fake_gh.prs[0]["state"] = "CLOSED"
    app = _make_app(tmp_path, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    posted = getattr(fake_gh, "issue_comments_posted", [])
    assert len(posted) == 1
    issue_number, body = posted[0]
    assert issue_number == 123
    assert "Citation drift detected" in body
    assert "_jobs.py:1" in body
    assert "ambiguous_basename" in body
    assert "job_finder/db/_jobs.py" in body
    assert "job_finder/web/scheduler/_jobs.py" in body
    state = json.loads(
        (tmp_path / ".var" / "charlie-work" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["issues"]["123"]
    assert entry["citation_drift_fingerprint"]
    assert "citation_drift_flagged_at" in entry
    drift_events = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_citation_drift_flagged"
    ]
    assert len(drift_events) == 1
    payload = drift_events[0]["payload"]
    cited = payload["drifted_citations"]
    assert len(cited) == 1
    assert cited[0]["citation"] == "_jobs.py:1"
    assert cited[0]["status"] == "ambiguous_basename"
    assert cited[0]["candidates"] == [
        "job_finder/db/_jobs.py",
        "job_finder/web/scheduler/_jobs.py",
    ]


def test_dispatch_does_not_flag_resolved_by_basename(tmp_path: Path) -> None:
    _write(tmp_path, "job_finder/web/ats_prober.py", ["x", "def f():", "    pass"])
    fake_gh = FakeGitHub()
    fake_gh.issues[0]["body"] = "The defect is at ats_prober.py:2 in the loop."
    fake_gh.prs[0]["state"] = "CLOSED"
    app = _make_app(tmp_path, fake_gh)

    result = app.dispatch(limit=1)

    assert result.ok is True
    assert result.data["selected_count"] == 1
    assert getattr(fake_gh, "issue_comments_posted", []) == []
    state = json.loads(
        (tmp_path / ".var" / "charlie-work" / "state.json").read_text(encoding="utf-8")
    )
    entry = state["issues"]["123"]
    assert entry.get("citation_drift_fingerprint") in (None, "")
    assert "citation_drift_flagged_at" not in entry
    drift_events = [
        e for e in state.get("events", []) if e.get("kind") == "dispatch_citation_drift_flagged"
    ]
    assert drift_events == []
