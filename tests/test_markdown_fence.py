from __future__ import annotations

from pathlib import Path

import pytest

from charlie_work.config import DispatchConfig, OrchestratorConfig, RuntimeConfig
from charlie_work.markdown_fence import MIN_FENCE_LENGTH, fence_for, fenced_block
from charlie_work.paths import runtime_paths
from charlie_work.prompts import TEMPLATE_DIR
from charlie_work.workflow import OrchestratorApp, _write_rework_prompt

TEMPLATES = ["worker.md", "worker_claude_code.md"]

SCOPE_CONTRACT_HEADING = "## Scope contract"


def _issue(body: str, number: int = 1) -> dict:
    return {
        "number": number,
        "title": "Fake issue title",
        "url": f"https://example.test/issues/{number}",
        "body": body,
    }


def _app(tmp_path: Path, config: OrchestratorConfig | None = None) -> OrchestratorApp:
    config = config or OrchestratorConfig()
    return OrchestratorApp(
        tmp_path, runtime_paths(tmp_path, config.runtime.state_dir), config, gh=None
    )


def _render(tmp_path: Path, issue: dict, template: str) -> str:
    config = OrchestratorConfig(dispatch=DispatchConfig(worker_template=template))
    return _app(tmp_path, config)._write_worker_prompt(issue).read_text(encoding="utf-8")


def test_fence_grows_past_the_longest_backtick_run() -> None:
    assert fence_for("no backticks") == "`" * MIN_FENCE_LENGTH
    assert fence_for("inline `code` only") == "`" * MIN_FENCE_LENGTH
    assert fence_for("a ``` fence") == "````"
    assert fence_for("a ````` long fence") == "``````"


def test_no_interior_line_can_close_the_block() -> None:
    body = "before\n```\nsneaky\n```\n````\nwider\n````\nafter"

    block = fenced_block(body, "md")
    lines = block.splitlines()
    opener = lines[0].removesuffix("md")

    assert lines[-1] == opener
    assert not any(line.strip().startswith(opener) for line in lines[1:-1]), (
        "an interior line can terminate the block -- the fence is too narrow"
    )


def test_content_is_embedded_verbatim() -> None:
    body = "  leading and trailing whitespace matters  \n\n"

    assert fenced_block(body, "md") == f"```md\n{body}\n```"


def test_empty_content_still_renders_a_minimum_fence() -> None:
    assert fenced_block("", "md") == "```md\n\n```"


@pytest.mark.parametrize("template", TEMPLATES)
def test_a_fenced_issue_body_does_not_break_out_of_its_block(
    tmp_path: Path, template: str
) -> None:
    body = (
        "Repro:\n\n```python\nprint(1)\n```\n\n"
        "## Acceptance criteria\n\n- the block must still be quoting me here"
    )
    rendered = _render(tmp_path, _issue(body), template)

    block = fenced_block(body, "md")
    assert block in rendered, "the body block is not wired into the prompt"
    assert "````md" in rendered, "the fence did not widen for a body containing a fence"

    tail = rendered[rendered.index(block) + len(block) :]
    assert SCOPE_CONTRACT_HEADING in tail, (
        "the scope contract rendered inside the issue-body block -- the body "
        "closed the fence early, which is exactly the #883 defect"
    )
    assert "- the block must still be quoting me here" in block


@pytest.mark.parametrize("template", TEMPLATES)
def test_a_null_body_renders_an_empty_block_rather_than_crashing(
    tmp_path: Path, template: str
) -> None:
    issue = _issue("")
    issue["body"] = None

    rendered = _render(tmp_path, issue, template)

    assert "```md\n\n```" in rendered
    assert "None" not in rendered.split(SCOPE_CONTRACT_HEADING)[0].split("## Issue body")[1]


def _render_via_pre_change_template(tmp_path: Path, issue: dict, template: str) -> str:
    prompts_dir = tmp_path / "pre-change-prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    shipped = (TEMPLATE_DIR / template).read_text(encoding="utf-8")
    assert "$issue_body_block" in shipped, (
        f"{template} no longer references $issue_body_block -- this test is comparing "
        f"the template against itself and can no longer detect a regression"
    )
    (prompts_dir / template).write_text(
        shipped.replace("$issue_body_block", "```md\n$issue_body\n```"), encoding="utf-8"
    )
    config = OrchestratorConfig(
        dispatch=DispatchConfig(worker_template=template),
        runtime=RuntimeConfig(prompts_dir=str(prompts_dir)),
    )
    return _app(tmp_path / "pre", config)._write_worker_prompt(issue).read_text(encoding="utf-8")


@pytest.mark.parametrize("template", TEMPLATES)
def test_a_body_without_a_fence_renders_byte_identical_to_pre_883(
    tmp_path: Path, template: str
) -> None:
    issue = _issue("Plain prose with `inline code` and no fenced block at all.")

    after = _render(tmp_path, issue, template)
    before = _render_via_pre_change_template(tmp_path, issue, template)

    assert after == before, (
        "a body with no fence of its own must render exactly as it did before #883"
    )


@pytest.mark.parametrize("template", TEMPLATES)
def test_a_body_with_a_fence_differs_from_pre_883_only_in_the_fence(
    tmp_path: Path, template: str
) -> None:
    issue = _issue("Repro:\n\n```python\nprint(1)\n```")

    after = _render(tmp_path, issue, template)
    before = _render_via_pre_change_template(tmp_path, issue, template)

    after_lines = after.splitlines()
    before_lines = before.splitlines()
    assert len(after_lines) == len(before_lines), "widening the fence must not add or remove lines"

    changed = [(b, a) for b, a in zip(before_lines, after_lines) if b != a]
    assert changed == [("```md", "````md"), ("```", "````")], (
        "a fenced body must differ from pre-#883 in exactly its two fence "
        f"lines and nothing else, but the diff was {changed}"
    )


REQUIRED_BEHAVIOR_HEADING = "## Required behavior"

FENCED_NOTE = (
    "Round 2 is not green. The new tests still fail:\n\n"
    "```\nFAILED tests/test_worker.py::test_worker_view_is_alive - TypeError\n```\n\n"
    "Fix the constructor call before reporting done."
)


def _pr(number: int = 2) -> dict:
    return {
        "number": number,
        "title": "Fake PR title",
        "url": f"https://example.test/pull/{number}",
        "headRefName": "agent/issue-1-fake",
    }


def _render_rework(tmp_path: Path, note: str, config: OrchestratorConfig | None = None) -> str:
    state_file = tmp_path / ".var" / "charlie-work" / "state.json"
    path = _write_rework_prompt(state_file, _pr(), 1, note, config or OrchestratorConfig())
    return path.read_text(encoding="utf-8")


def _render_rework_via_pre_change_template(tmp_path: Path, note: str) -> str:
    prompts_dir = tmp_path / "pre-change-prompts"
    prompts_dir.mkdir(parents=True, exist_ok=True)
    shipped = (TEMPLATE_DIR / "rework.md").read_text(encoding="utf-8")
    assert "$dispatch_note_block" in shipped, (
        "rework.md no longer references $dispatch_note_block -- this test is "
        "comparing the template against itself and cannot detect a regression"
    )
    (prompts_dir / "rework.md").write_text(
        shipped.replace("$dispatch_note_block", "```md\n$dispatch_note\n```"), encoding="utf-8"
    )
    config = OrchestratorConfig(runtime=RuntimeConfig(prompts_dir=str(prompts_dir)))
    return _render_rework(tmp_path / "pre", note, config)


def test_a_fenced_dispatch_note_does_not_break_out_of_its_block(tmp_path: Path) -> None:
    rendered = _render_rework(tmp_path, FENCED_NOTE)

    block = fenced_block(FENCED_NOTE, "md")
    assert block in rendered, "the dispatch note is not wired into the rework brief"
    assert "````md" in rendered, "the fence did not widen for a note containing a fence"

    tail = rendered[rendered.index(block) + len(block) :]
    assert REQUIRED_BEHAVIOR_HEADING in tail, (
        "the required-behavior section rendered inside the orchestrator-review "
        "block -- exactly the corruption observed in pr-182's brief"
    )


def test_a_dispatch_note_without_a_fence_renders_byte_identical_to_pre_883(
    tmp_path: Path,
) -> None:
    note = "Plain review prose with `inline code` and no fenced block at all."

    after = _render_rework(tmp_path, note)
    before = _render_rework_via_pre_change_template(tmp_path, note)

    assert after == before, (
        "a note with no fence of its own must render exactly as it did before #883"
    )


def test_a_fenced_dispatch_note_differs_from_pre_883_only_in_the_fence(
    tmp_path: Path,
) -> None:
    after = _render_rework(tmp_path, FENCED_NOTE)
    before = _render_rework_via_pre_change_template(tmp_path, FENCED_NOTE)

    after_lines = after.splitlines()
    before_lines = before.splitlines()
    assert len(after_lines) == len(before_lines)

    changed = [(b, a) for b, a in zip(before_lines, after_lines) if b != a]
    assert changed == [("```md", "````md"), ("```", "````")], (
        "a fenced note must differ from pre-#883 in exactly its two fence "
        f"lines and nothing else, but the diff was {changed}"
    )
