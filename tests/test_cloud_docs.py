"""The operator docs name what the cloud harness code defines.

Each expectation is derived from the code (the watcher's markers, the config
dataclass's fields, the harness registry), so a new marker, field or harness
fails here until the docs name it.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from charlie_work.cloud_config import CloudConfig
from charlie_work.cloud_session import bootstrap, watch
from charlie_work.harnesses import HARNESS_REGISTRY

ROOT = Path(__file__).resolve().parents[1]


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _section(text: str, heading: str) -> str:
    """The body of the ``## heading`` section of ``text``, up to the next ``## `` heading."""
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    assert match, f"no `## {heading}` section"
    return match.group(1)


_MARKERS = sorted(
    value
    for name, value in vars(watch).items()
    if name.startswith("MARK_") and isinstance(value, str)
)


def test_the_watcher_defines_six_markers() -> None:
    assert len(_MARKERS) == 6


def test_the_runbook_documents_every_watcher_marker() -> None:
    section = _section(_read("docs/RUNBOOK.md"), "Cloud workers (`claude-cloud`)")
    missing = [marker for marker in _MARKERS if f"`{marker}" not in section]
    assert not missing, f"watcher markers missing from the runbook: {missing}"


def test_the_runbook_gives_the_stop_text_and_the_stored_prompt() -> None:
    section = _section(_read("docs/RUNBOOK.md"), "Cloud workers (`claude-cloud`)")
    assert bootstrap.STOP_TEXT in section
    assert "bootstrap.TASK_PROMPT" in section


def test_the_runbook_names_every_nonzero_exit_code() -> None:
    section = _section(_read("docs/RUNBOOK.md"), "Cloud workers (`claude-cloud`)")
    codes = {
        value
        for name, value in vars(watch).items()
        if name.startswith("EXIT_") and isinstance(value, int) and value
    }
    rows = [line for line in section.splitlines() if line.startswith("| `CLOUD_")]
    documented = {int(code) for row in rows for code in re.findall(r"\b\d\b", row.split("|")[2])}
    assert codes <= documented


def test_workflows_documents_every_cloud_config_field() -> None:
    section = _section(_read("docs/WORKFLOWS.md"), "(e) claude-cloud worker harness")
    missing = [
        field.name
        for field in dataclasses.fields(CloudConfig)
        if not re.search(rf"^\| `{field.name}` \|", section, re.M)
    ]
    assert not missing, f"cloud config fields missing from WORKFLOWS.md: {missing}"


def test_architecture_lists_every_registered_harness() -> None:
    section = _section(_read("docs/ARCHITECTURE.md"), "Adapter boundary")
    missing = [
        harness
        for harness in sorted(HARNESS_REGISTRY)
        if not re.search(rf"^- `{re.escape(harness)}` ", section, re.M)
    ]
    assert not missing, f"registered harnesses missing from ARCHITECTURE.md: {missing}"


@pytest.mark.parametrize("term", ["Watcher", "Prompt branch", "Outcome branch"])
def test_context_defines_the_cloud_terms(term: str) -> None:
    text = _read("CONTEXT.md")
    assert re.search(rf"^\*\*{re.escape(term)}\*\*:\n.+\n_Avoid_:", text, re.M)


def test_the_design_is_marked_built_and_holds_the_spec() -> None:
    design = _read("docs/design/2026-12-11-cloud-execution.md")
    assert re.search(r"^Status: built\b", design, re.M)
    assert "\n## Spec\n" in design


@pytest.mark.parametrize(
    ("path", "heading"),
    [
        ("docs/RUNBOOK.md", "Cloud workers (`claude-cloud`)"),
        ("docs/WORKFLOWS.md", "(e) claude-cloud worker harness"),
    ],
)
def test_the_cloud_docs_name_the_flag_that_runs_the_cloud_checks(path: str, heading: str) -> None:
    section = _section(_read(path), heading)
    assert "charlie doctor --adapter-probe" in section
    assert not re.findall(r"charlie doctor(?! --adapter-probe)", section)
