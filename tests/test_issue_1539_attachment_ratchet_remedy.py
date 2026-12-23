from __future__ import annotations

import difflib
from pathlib import Path

from _fakes_github import FakeGitHub
from charlie_work.attachment_budget_prompt import render_attachment_budget_section
from charlie_work.attachment_contracts import baseline_dir
from charlie_work.attachment_contracts.baseline import BASELINE_DIRNAME
from charlie_work.attachment_contracts.review_delta import (
    BudgetSection,
    RatchetablePoint,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.paths import runtime_paths
from charlie_work.workflow import OrchestratorApp


def test_render_section_with_ratchetable_point_emits_remedy() -> None:
    ratchetable = (
        RatchetablePoint(
            kind="class",
            identity="Foo",
            file="src/foo.py",
            baseline_members=10,
            live_count=5,
        ),
    )
    section = BudgetSection(
        bumps=(),
        blocking_bumps=(),
        saturated_touched=(),
        redirects_not_taken=(),
        ratchetable=ratchetable,
    )
    text = render_attachment_budget_section(section)
    assert "python -m charlie_work.attachment_contracts baseline --ratchet" in text
    assert ".attachment-budgets/" in text
    assert "same PR" in text or "this PR" in text
    assert "ratchet" in text.lower()
    assert "not a bump" in text.lower()
    assert "5" in text
    assert "10" in text
    assert "Foo" in text
    assert "src/foo.py" in text


def test_render_section_without_ratchetable_has_no_remedy() -> None:
    section = BudgetSection(
        bumps=(),
        blocking_bumps=(),
        saturated_touched=(),
        redirects_not_taken=(),
        ratchetable=(),
    )
    text = render_attachment_budget_section(section)
    assert "baseline --ratchet" not in text


def _doc(entries: list[dict]) -> dict:
    return {
        "version": 1,
        "generated_by": "test",
        "generated_at": "2026-08-25T00:00:00Z",
        "floor": 1,
        "entries": entries,
    }


def _entry(identity: str, file: str, member_count: int) -> dict:
    return {
        "kind": "class",
        "identity": identity,
        "file": file,
        "member_count": member_count,
        "boundary": 4.0,
        "bumps": [],
    }


def _class_source(name: str, n_methods: int) -> str:
    lines = [f"class {name}:"]
    for i in range(n_methods):
        suffix = chr(ord("a") + i)
        lines.append(f"    def do_{suffix}(self):")
        lines.append(f"        return {i}")
    return "\n".join(lines) + "\n"


def _src_diff(path: str, base_text: str, head_text: str) -> str:
    diff_lines = list(
        difflib.unified_diff(
            base_text.splitlines(keepends=True),
            head_text.splitlines(keepends=True),
            fromfile=f"a/{path}",
            tofile=f"b/{path}",
            n=3,
        )
    )
    body = "".join(diff_lines)
    return f"diff --git a/{path} b/{path}\nindex 111..222 100644\n" + body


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


def test_shrunk_point_in_packet_yields_ratchet_remedy(tmp_path: Path) -> None:
    base = _doc([_entry("Foo", "src/foo.py", 10)])
    baseline_dir.dump(base, tmp_path / BASELINE_DIRNAME)

    base_src = _class_source("Foo", 10)
    foo_path = tmp_path / "src" / "foo.py"
    foo_path.parent.mkdir(parents=True, exist_ok=True)
    foo_path.write_text(base_src, encoding="utf-8")

    head_src = _class_source("Foo", 5)
    diff = _src_diff("src/foo.py", base_src, head_src)

    packet = _build_packet(tmp_path, diff)

    assert "## Attachment-budget diff" in packet
    assert "live member count" in packet
    assert "is below baseline" in packet
    assert "not a bump" in packet.lower()
    assert "python -m charlie_work.attachment_contracts baseline --ratchet" in packet
    assert ".attachment-budgets/" in packet
    assert "$attachment_budget_section" not in packet


def test_review_md_states_ratchet_not_tamper() -> None:
    from charlie_work.prompts import TEMPLATE_DIR

    review_md = (TEMPLATE_DIR / "review.md").read_text(encoding="utf-8")
    assert "ratchet" in review_md.lower()
    assert "tamper" in review_md.lower()
    assert "not" in review_md.lower() and "flag" in review_md.lower()
