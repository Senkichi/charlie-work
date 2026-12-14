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


# Issue #3811 ci-fleet dedupe: the report scored the five non-kept rows
# "equal" to [CLOUD_BRANCH_REJECTED] because every generated row executes the
# same membership predicate against the same runbook section. Coverage-equal
# is not assertion-equal: each row asserts that the runbook names its own
# marker, which the kept row never checks:
# - CLOUD_OUTCOME_INVALID: the outcome-invalid marker spelling.
# - CLOUD_SESSION_TIMEOUT: the session-timeout marker spelling.
# - CLOUD_STOP_UNDELIVERED: the stop-undelivered marker spelling.
# - CLOUD_UNAVAILABLE: the unavailable marker spelling.
# - CLOUD_WATCHER_ERROR: the watcher-error marker spelling.
# The rows stay generated from watch.MARK_* so a new marker joins the
# enumeration automatically. Removing an existing leaf id would fail the
# collect-only gate (#1538), whose only waiver is the operator-applied
# collect-gate-exempt label.
@pytest.mark.parametrize("marker", _MARKERS)
def test_the_runbook_documents_every_watcher_marker(marker: str) -> None:
    section = _section(_read("docs/RUNBOOK.md"), "Cloud workers (`claude-cloud`)")
    assert f"`{marker}" in section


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


# Issue #3811 ci-fleet dedupe: the report scored the ten non-kept rows
# "equal" to [allow_public_repo] because every generated row executes the same
# table-row regex against the same WORKFLOWS section. Coverage-equal is not
# assertion-equal: each row asserts that the table documents its own field,
# which the kept row never checks:
# - command: the executable override field's table row.
# - enabled: the cloud-enablement field's table row.
# - fire_token_env: the token-environment-variable field's table row.
# - launch_prefix: the launch-command-prefix field's table row.
# - max_concurrent_sessions: the concurrency-cap field's table row.
# - max_session_minutes: the session-time-cap field's table row.
# - poll_seconds: the polling-interval field's table row.
# - strip_session_footer: the footer-stripping field's table row.
# - trigger_id: the trigger-identifier field's table row.
# - worker_env: the worker-environment-mapping field's table row.
# The rows stay generated from dataclasses.fields(CloudConfig) so a new field
# joins the enumeration automatically. Removing an existing leaf id would
# fail the collect-only gate (#1538), whose only waiver is the
# operator-applied collect-gate-exempt label.
@pytest.mark.parametrize("field", [f.name for f in dataclasses.fields(CloudConfig)])
def test_workflows_documents_every_cloud_config_field(field: str) -> None:
    section = _section(_read("docs/WORKFLOWS.md"), "(e) claude-cloud worker harness")
    assert re.search(rf"^\| `{field}` \|", section, re.M)


# Issue #3811 ci-fleet dedupe: the report scored the six non-kept rows
# "equal" to [api] because every generated row executes the same bullet regex
# against the same ARCHITECTURE section. Coverage-equal is not
# assertion-equal: each row asserts that the adapter boundary names its own
# harness key, which the kept row never checks:
# - claude-cloud: the claude-cloud harness bullet.
# - claude-code: the claude-code harness bullet.
# - command: the command harness bullet.
# - devin-shell: the devin-shell harness bullet.
# - manual: the manual harness bullet.
# - opencode: the opencode harness bullet.
# The rows stay generated from HARNESS_REGISTRY so a new harness joins the
# enumeration automatically. Removing an existing leaf id would fail the
# collect-only gate (#1538), whose only waiver is the operator-applied
# collect-gate-exempt label.
@pytest.mark.parametrize("harness", sorted(HARNESS_REGISTRY))
def test_architecture_lists_every_registered_harness(harness: str) -> None:
    section = _section(_read("docs/ARCHITECTURE.md"), "Adapter boundary")
    assert re.search(rf"^- `{re.escape(harness)}` ", section, re.M)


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
