from __future__ import annotations

import difflib
import json
from pathlib import Path

from _fakes_github import FakeGitHub
from charlie_work.attachment_contracts import baseline_dir
from charlie_work.attachment_contracts.baseline import BASELINE_DIRNAME
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp


def _doc(entries: list[dict]) -> dict:
    return {
        "version": 1,
        "generated_by": "test",
        "generated_at": "2026-08-25T00:00:00Z",
        "floor": 1,
        "entries": entries,
    }


def _entry(identity: str, file: str, member_count: int, bumps: list[dict] | None = None) -> dict:
    return {
        "kind": "class",
        "identity": identity,
        "file": file,
        "member_count": member_count,
        "boundary": 4.0,
        "bumps": bumps or [],
    }


def _bump(to: int, actor: str, ack: str, reason: str = "growth") -> dict:
    return {"to": to, "reason": reason, "actor": actor, "ack": ack}


def _plant_baseline(root: Path, document: dict) -> None:
    baseline_dir.dump(document, root / BASELINE_DIRNAME)


def _git_diff_for_baseline(base_doc: dict, head_doc: dict) -> str:
    base_files = baseline_dir.document_files(base_doc)
    head_files = baseline_dir.document_files(head_doc)
    sections: list[str] = []
    for rel in sorted(set(base_files) | set(head_files)):
        old = base_files.get(rel)
        new = head_files.get(rel)
        if old == new:
            continue
        repo_path = f"{BASELINE_DIRNAME}/{rel}"
        header = f"diff --git a/{repo_path} b/{repo_path}\n"
        if old is None:
            header += "new file mode 100644\nindex 0000000..1234567\n"
        elif new is None:
            header += "deleted file mode 100644\nindex 1234567..0000000\n"
        else:
            header += "index 111..222 100644\n"
        body = "".join(
            difflib.unified_diff(
                old.splitlines(keepends=True) if old is not None else [],
                new.splitlines(keepends=True) if new is not None else [],
                fromfile=f"a/{repo_path}" if old is not None else "/dev/null",
                tofile=f"b/{repo_path}" if new is not None else "/dev/null",
                n=3,
            )
        )
        sections.append(header + body)
    return "".join(sections)


def _src_file_diff(path: str, extra_content: str = "line 200\n") -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        "index 111..222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1,1 +1,2 @@\n"
        " existing line\n"
        f"+{extra_content}"
    )


def _build_packet(tmp_path: Path, diff: str) -> str:
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = diff
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    result = app.review(456)
    assert result.ok is True, result.message
    packet = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456" / "review-prompt.md"
    return packet.read_text(encoding="utf-8")


def _build_packet_with_comments(tmp_path: Path, diff: str, comments: list[dict]) -> str:
    fake_gh = FakeGitHub()
    fake_gh.diffs[456] = diff
    fake_gh.pr_external_issue_comments[456] = comments
    config = OrchestratorConfig()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    app = OrchestratorApp(tmp_path, paths, config, fake_gh)
    result = app.review(456)
    assert result.ok is True, result.message
    packet = tmp_path / ".var" / "charlie-work" / "prs" / "pr-456" / "review-prompt.md"
    return packet.read_text(encoding="utf-8")


def _advisories_comment(records: list[dict]) -> dict:
    from charlie_work.attachment_contracts.hook_entry import ADVISORY_COMMENT_MARKER

    body = ADVISORY_COMMENT_MARKER + "\n```json\n" + json.dumps(records) + "\n```\n"
    return {"body": body}


def test_no_baselined_touch_section_absent(tmp_path: Path) -> None:
    diff = _src_file_diff("src/unrelated.py")
    packet = _build_packet(tmp_path, diff)

    assert "## Attachment-budget diff" not in packet
    assert "$attachment_budget_section" not in packet


def test_touches_baselined_host_file_yields_saturated_row(tmp_path: Path) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    _plant_baseline(tmp_path, base)

    diff = _src_file_diff("src/foo.py")
    packet = _build_packet(tmp_path, diff)

    assert "## Attachment-budget diff" in packet
    assert "Foo" in packet
    assert "frozen at 10 members" in packet
    assert "$attachment_budget_section" not in packet


def test_worker_bump_with_source_id_ack_is_blocking(tmp_path: Path) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    head = _doc([_entry("Foo", "src/foo.py", 10, [_bump(12, "worker", "dispatch:abc123")])])
    _plant_baseline(tmp_path, base)

    diff = _git_diff_for_baseline(base, head)
    packet = _build_packet(tmp_path, diff)

    assert "## Attachment-budget diff" in packet
    assert "BLOCKING" in packet
    assert "worker may not justify its own bump" in packet.lower()
    assert "$attachment_budget_section" not in packet


def test_worker_bump_with_issue_ack_no_blocking_and_suppressed(tmp_path: Path) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    head = _doc([_entry("Foo", "src/foo.py", 10, [_bump(12, "worker", "#123")])])
    _plant_baseline(tmp_path, base)

    diff = _git_diff_for_baseline(base, head)
    packet = _build_packet(tmp_path, diff)

    assert "## Attachment-budget diff" in packet
    assert "BLOCKING" not in packet
    assert "frozen at 10 members" not in packet
    assert "$attachment_budget_section" not in packet


def test_head_reconstruction_failure_yields_could_not_evaluate_note(tmp_path: Path) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    _plant_baseline(tmp_path, base)

    entry_rel = ".attachment-budgets/entries/src/foo.py/class--Foo.json"
    bogus_diff = (
        f"diff --git a/{entry_rel} b/{entry_rel}\n"
        "index 111..222 100644\n"
        f"--- a/{entry_rel}\n"
        f"+++ b/{entry_rel}\n"
        "@@ -1,3 +1,3 @@\n"
        " THIS CONTEXT DOES NOT MATCH ANYTHING\n"
        "-old\n"
        "+new\n"
        " more-mismatched-context\n"
    )
    packet = _build_packet(tmp_path, bogus_diff)

    assert "## Attachment-budget diff" in packet
    assert "could not evaluate" in packet
    assert "$attachment_budget_section" not in packet


def test_pr_comment_advisories_yield_redirects_not_taken(tmp_path: Path) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    _plant_baseline(tmp_path, base)

    diff = _src_file_diff("src/foo.py")
    comment = _advisories_comment(
        [
            {
                "severity": "block",
                "file": "src/foo.py",
                "identity": "Foo",
                "message": "Foo is saturated",
                "redirect": "src/foo_extra.py",
                "timestamp": "2026-08-25T00:00:00+00:00",
            }
        ]
    )
    packet = _build_packet_with_comments(tmp_path, diff, [comment])

    assert "## Attachment-budget diff" in packet
    assert "redirect not taken" in packet
    assert "src/foo_extra.py" in packet
    assert "advisories log not available" not in packet
    assert "$attachment_budget_section" not in packet


def test_pr_comment_present_empty_suppresses_log_not_available_note(
    tmp_path: Path,
) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    _plant_baseline(tmp_path, base)

    diff = _src_file_diff("src/foo.py")
    comment = _advisories_comment([])
    packet = _build_packet_with_comments(tmp_path, diff, [comment])

    assert "## Attachment-budget diff" in packet
    assert "advisories log not available" not in packet
    assert "redirect not taken" not in packet
    assert "$attachment_budget_section" not in packet


def test_no_pr_comment_no_local_log_yields_log_not_available_note(
    tmp_path: Path,
) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    _plant_baseline(tmp_path, base)

    diff = _src_file_diff("src/foo.py")
    packet = _build_packet(tmp_path, diff)

    assert "## Attachment-budget diff" in packet
    assert "advisories log not available" in packet
    assert "$attachment_budget_section" not in packet


def test_no_pr_comment_falls_back_to_local_log(tmp_path: Path) -> None:
    from charlie_work.attachment_contracts.hook_entry import _ADVISORY_LOG_REL

    base = _doc([_entry("Foo", "src/foo.py", 10)])
    _plant_baseline(tmp_path, base)

    log_path = tmp_path / _ADVISORY_LOG_REL
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        json.dumps(
            {
                "severity": "block",
                "file": "src/foo.py",
                "identity": "Foo",
                "message": "Foo is saturated",
                "redirect": "src/foo_extra.py",
                "timestamp": "2026-08-25T00:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    diff = _src_file_diff("src/foo.py")
    packet = _build_packet(tmp_path, diff)

    assert "## Attachment-budget diff" in packet
    assert "redirect not taken" in packet
    assert "src/foo_extra.py" in packet
    assert "advisories log not available" not in packet
    assert "$attachment_budget_section" not in packet


def test_pr_comment_wins_over_local_log(tmp_path: Path) -> None:
    from charlie_work.attachment_contracts.hook_entry import _ADVISORY_LOG_REL

    base = _doc([_entry("Foo", "src/foo.py", 10)])
    _plant_baseline(tmp_path, base)

    log_path = tmp_path / _ADVISORY_LOG_REL
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        json.dumps(
            {
                "severity": "block",
                "file": "src/foo.py",
                "identity": "Foo",
                "message": "local log record",
                "redirect": "src/local_only.py",
                "timestamp": "2026-08-25T00:00:00+00:00",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    diff = _src_file_diff("src/foo.py")
    comment = _advisories_comment(
        [
            {
                "severity": "block",
                "file": "src/foo.py",
                "identity": "Foo",
                "message": "comment record",
                "redirect": "src/comment_only.py",
                "timestamp": "2026-08-25T00:00:00+00:00",
            }
        ]
    )
    packet = _build_packet_with_comments(tmp_path, diff, [comment])

    assert "## Attachment-budget diff" in packet
    assert "src/comment_only.py" in packet
    assert "src/local_only.py" not in packet
    assert "$attachment_budget_section" not in packet


def test_non_marker_comment_does_not_count_as_channel(tmp_path: Path) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    _plant_baseline(tmp_path, base)

    diff = _src_file_diff("src/foo.py")
    packet = _build_packet_with_comments(tmp_path, diff, [{"body": "looks good to me"}])

    assert "## Attachment-budget diff" in packet
    assert "advisories log not available" in packet
    assert "$attachment_budget_section" not in packet


def test_most_recent_marker_comment_wins(tmp_path: Path) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    _plant_baseline(tmp_path, base)

    diff = _src_file_diff("src/foo.py")
    old_comment = _advisories_comment(
        [
            {
                "severity": "block",
                "file": "src/foo.py",
                "identity": "Foo",
                "message": "stale",
                "redirect": "src/stale.py",
                "timestamp": "2026-08-25T00:00:00+00:00",
            }
        ]
    )
    new_comment = _advisories_comment(
        [
            {
                "severity": "block",
                "file": "src/foo.py",
                "identity": "Foo",
                "message": "fresh",
                "redirect": "src/fresh.py",
                "timestamp": "2026-08-25T01:00:00+00:00",
            }
        ]
    )
    packet = _build_packet_with_comments(tmp_path, diff, [old_comment, new_comment])

    assert "## Attachment-budget diff" in packet
    assert "src/fresh.py" in packet
    assert "src/stale.py" not in packet
    assert "$attachment_budget_section" not in packet
