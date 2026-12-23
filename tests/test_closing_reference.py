from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from _src_ast import parsed, source_files, source_text

from charlie_work.closing_reference import (
    ValidationResult,
    closing_issues_referenced_numbers,
    validate_closing_reference,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.instrumentation import query_events

_SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "charlie_work"


class _FakeIssueViewer:
    def __init__(self, state: str | None = "OPEN", *, raises: bool = False) -> None:
        self._state = state
        self._raises = raises
        self.calls: list[int] = []

    def issue_view(self, number: int) -> dict[str, Any]:
        self.calls.append(number)
        if self._raises:
            raise RuntimeError("gh unavailable")
        if self._state is None:
            return {}
        return {"number": number, "state": self._state}


def test_wrong_number_is_rewritten_to_canonical() -> None:
    body = "Closes #7\n\nSalvaged by the orchestrator from a worker branch."

    result = validate_closing_reference(body, 42, "owner/repo")

    assert isinstance(result, ValidationResult)
    assert result.changed is True
    assert "Closes #42" in result.body
    assert "Closes #7" not in result.body
    assert result.findings == ("closing reference rewritten",)


def test_missing_closing_line_is_added() -> None:
    body = "Salvaged by the orchestrator from a worker branch."

    result = validate_closing_reference(body, 42, "owner/repo")

    assert result.changed is True
    assert result.body.startswith("Closes #42\n\n")
    assert "Salvaged by the orchestrator" in result.body
    assert result.findings == ("missing closing line added",)


def test_missing_closing_line_on_empty_body() -> None:
    result = validate_closing_reference("", 42, "owner/repo")

    assert result.body == "Closes #42"
    assert result.changed is True


def test_correct_bare_reference_is_left_untouched() -> None:
    body = "Closes #42\n\nSalvaged by the orchestrator from a worker branch."

    result = validate_closing_reference(body, 42, "owner/repo")

    assert result.body == body
    assert result.changed is False
    assert result.findings == ()


def test_correct_cross_repo_form_preserved_untouched() -> None:
    body = "Closes owner/repo#42\n\nSalvaged by the orchestrator from a worker branch."

    result = validate_closing_reference(body, 42, "owner/repo")

    assert result.body == body
    assert result.changed is False
    assert "owner/repo#42" in result.body


def test_wrong_cross_repo_qualifier_is_rewritten_with_the_correct_repo() -> None:
    body = "Closes other/repo#42\n\nSalvaged by the orchestrator from a worker branch."

    result = validate_closing_reference(body, 42, "owner/repo")

    assert result.changed is True
    assert "owner/repo#42" in result.body
    assert "other/repo#42" not in result.body


def test_wrong_number_with_cross_repo_qualifier_preserves_qualified_style() -> None:
    body = "Closes owner/repo#7\n\nrest"

    result = validate_closing_reference(body, 42, "owner/repo")

    assert result.changed is True
    assert "Closes owner/repo#42" in result.body


def test_multiple_closing_lines_collapsed_to_one() -> None:
    body = "Closes #1\nFixes #2\n\nrest of body"

    result = validate_closing_reference(body, 42, "owner/repo")

    assert result.changed is True
    assert result.body.count("Closes #42") == 1
    assert "#1" not in result.body
    assert "#2" not in result.body
    assert result.findings == ("multiple closing lines collapsed to one",)


def test_matching_prose_earlier_in_body_does_not_shadow_the_real_line() -> None:
    body = (
        "Note: someone once wrote Closes #99 here by mistake in prose.\n\nCloses #99\n\nmore text"
    )

    result = validate_closing_reference(body, 6, "owner/repo")

    assert result.changed is True
    assert "someone once wrote Closes #99 here by mistake in prose." in result.body
    assert "Closes #6" in result.body
    lines = result.body.splitlines()
    structured_lines = [ln for ln in lines if ln.strip() in ("Closes #99", "Closes #6")]
    assert structured_lines == ["Closes #6"]


def test_matching_prose_earlier_in_body_does_not_shadow_removed_duplicate() -> None:
    body = "Text that mentions Closes #2 in passing.\n\nCloses #1\nCloses #2\n\nrest"

    result = validate_closing_reference(body, 42, "owner/repo")

    assert result.changed is True
    assert "Text that mentions Closes #2 in passing." in result.body
    lines = result.body.splitlines()
    structured_lines = [
        ln for ln in lines if ln.strip() in ("Closes #1", "Closes #2", "Closes #42")
    ]
    assert structured_lines == ["Closes #42"]


def test_fixes_keyword_recognized_same_as_closes() -> None:
    body = "Fixes #42\n\nrest"

    result = validate_closing_reference(body, 42, "owner/repo")

    assert result.changed is False


def test_keyword_mid_sentence_is_not_mistaken_for_a_structured_line() -> None:
    body = "This closes #4 loose ends in the implementation."

    result = validate_closing_reference(body, 42, "owner/repo")

    assert result.changed is True
    assert result.body.startswith("Closes #42\n\n")
    assert "closes #4 loose ends" in result.body


def test_closed_issue_target_is_logged_but_body_still_usable() -> None:
    body = "Closes #42\n\nrest"
    gh = _FakeIssueViewer(state="CLOSED")

    result = validate_closing_reference(body, 42, "owner/repo", gh=gh)

    assert result.target_issue_open is False
    assert result.body == body
    assert result.changed is False
    assert gh.calls == [42]


def test_open_issue_target_probed() -> None:
    gh = _FakeIssueViewer(state="OPEN")

    result = validate_closing_reference("Closes #42\n\nrest", 42, "owner/repo", gh=gh)

    assert result.target_issue_open is True


def test_no_probe_when_gh_not_supplied() -> None:
    result = validate_closing_reference("Closes #42\n\nrest", 42, "owner/repo")

    assert result.target_issue_open is None


def test_probe_failure_degrades_to_none_without_raising() -> None:
    gh = _FakeIssueViewer(raises=True)

    result = validate_closing_reference("Closes #42\n\nrest", 42, "owner/repo", gh=gh)

    assert result.target_issue_open is None
    assert result.body == "Closes #42\n\nrest"


def test_probe_returning_empty_dict_degrades_to_none() -> None:
    gh = _FakeIssueViewer(state=None)

    result = validate_closing_reference("Closes #42\n\nrest", 42, "owner/repo", gh=gh)

    assert result.target_issue_open is None


def test_never_raises_on_malformed_input() -> None:
    body = "Closes #1 (?:weird) [brackets] $pecial\nFixes #2\n"

    result = validate_closing_reference(body, 99, "owner/repo")

    assert isinstance(result, ValidationResult)
    assert "Closes #99" in result.body


def test_validation_result_is_frozen() -> None:
    result = validate_closing_reference("Closes #1\n", 1, "owner/repo")
    try:
        result.changed = False  # type: ignore[misc]
    except Exception as exc:
        assert "frozen" in str(exc).lower() or "FrozenInstanceError" in type(exc).__name__
    else:
        raise AssertionError("ValidationResult must be frozen")


def test_closing_issues_referenced_numbers_parses_graphql_shape() -> None:
    pr_view = {
        "closingIssuesReferences": [
            {"number": 42, "title": "some issue"},
            {"number": 7, "title": "another issue"},
        ]
    }

    assert closing_issues_referenced_numbers(pr_view) == {42, 7}


def test_closing_issues_referenced_numbers_empty_on_missing_field() -> None:
    assert closing_issues_referenced_numbers({}) == set()


def test_closing_issues_referenced_numbers_empty_on_malformed_field() -> None:
    assert closing_issues_referenced_numbers({"closingIssuesReferences": "not-a-list"}) == set()
    assert (
        closing_issues_referenced_numbers(
            {"closingIssuesReferences": [{"number": "not-an-int"}, {"no_number": 1}]}
        )
        == set()
    )


class _FileFacts(NamedTuple):
    has_raw_call: bool
    has_wrapper_call: bool
    uses_validator: bool


def _call_site_facts(tree: ast.AST) -> tuple[bool, bool]:
    aliases: set[str] = set()
    name_calls: set[str] = set()
    raw_call = False
    wrapper_call = False

    def collect_alias(node: ast.Assign) -> None:
        value = node.value
        is_getattr_alias = (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Name)
            and value.func.id == "getattr"
            and len(value.args) >= 2
            and isinstance(value.args[1], ast.Constant)
            and value.args[1].value == "pr_create"
        )
        is_attribute_alias = isinstance(value, ast.Attribute) and value.attr == "pr_create"
        if is_getattr_alias or is_attribute_alias:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    aliases.add(target.id)

    stack = [tree]
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "pr_create":
            for inner in ast.walk(node):
                if isinstance(inner, ast.Assign):
                    collect_alias(inner)
                elif (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Name)
                    and inner.func.id == "create_pr_with_retry"
                ):
                    wrapper_call = True
            continue
        if isinstance(node, ast.Assign):
            collect_alias(node)
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "pr_create":
                raw_call = True
            elif isinstance(func, ast.Name):
                name_calls.add(func.id)
                if func.id == "create_pr_with_retry":
                    wrapper_call = True
        stack.extend(ast.iter_child_nodes(node))

    return raw_call or bool(name_calls & aliases), wrapper_call


def _imports_and_uses_validator(tree: ast.AST) -> bool:
    imported = False
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "closing_reference":
            if any(alias.name == "validate_closing_reference" for alias in node.names):
                imported = True
        elif isinstance(node, ast.ImportFrom) and node.module == "charlie_work.closing_reference":
            if any(alias.name == "validate_closing_reference" for alias in node.names):
                imported = True
    if not imported:
        return False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "validate_closing_reference"
        ):
            return True
    return False


@pytest.fixture(scope="module")
def pr_create_call_sites() -> dict[Path, _FileFacts]:
    facts: dict[Path, _FileFacts] = {}
    for path in source_files(_SRC_ROOT):
        text = source_text(path)
        if "pr_create" not in text and "create_pr_with_retry" not in text:
            continue
        tree = parsed(path)
        raw_call, wrapper_call = _call_site_facts(tree)
        uses_validator = _imports_and_uses_validator(tree) if wrapper_call else False
        facts[path.relative_to(_SRC_ROOT)] = _FileFacts(raw_call, wrapper_call, uses_validator)
    return facts


def test_every_pr_create_call_site_routes_through_the_validator(
    pr_create_call_sites: dict[Path, _FileFacts],
) -> None:
    offenders: list[str] = []
    scanned_with_call_site: list[str] = []

    for rel, facts in pr_create_call_sites.items():
        if not facts.has_wrapper_call:
            continue
        scanned_with_call_site.append(rel.name)
        if not facts.uses_validator:
            offenders.append(rel.name)

    assert "effects_pr.py" in scanned_with_call_site
    assert "reconcile_salvage.py" in scanned_with_call_site

    assert offenders == [], (
        f"Module(s) call create_pr_with_retry without routing through "
        f"validate_closing_reference first: {offenders}"
    )


def test_every_pr_create_call_site_routes_through_the_retry_wrapper(
    pr_create_call_sites: dict[Path, _FileFacts],
) -> None:
    bypass_offenders = [
        rel.name
        for rel, facts in pr_create_call_sites.items()
        if rel.name != "pr_create_retry.py" and facts.has_raw_call
    ]
    wrapper_consumers = [
        rel.name for rel, facts in pr_create_call_sites.items() if facts.has_wrapper_call
    ]

    retry_facts = next(
        (f for rel, f in pr_create_call_sites.items() if rel.name == "pr_create_retry.py"),
        None,
    )
    assert retry_facts is not None and retry_facts.has_raw_call

    assert "effects_pr.py" in wrapper_consumers
    assert "reconcile_salvage.py" in wrapper_consumers

    assert bypass_offenders == [], (
        f"Module(s) call gh.pr_create directly, bypassing the bounded outer "
        f"retry + duplicate-PR guard (cw#1273): {bypass_offenders}"
    )


def _salvage_labels(config: OrchestratorConfig) -> tuple[set[str], set[str]]:
    active = {config.labels.in_progress}
    issue = {config.labels.in_progress}
    return active, issue


def test_open_salvage_pr_logs_unlinked_event_on_mismatch(tmp_path: Path) -> None:
    from _salvage_fixtures import _SalvageTestGitHub

    from charlie_work.workflow import _open_salvage_pr

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")
    config = OrchestratorConfig()
    active_labels, issue_labels = _salvage_labels(config)
    gh = _SalvageTestGitHub(repo_root=tmp_path, closing_issue_numbers=[999])

    pr_number, error, _closing_ref = _open_salvage_pr(
        gh=gh,
        config=config,
        repo_root=tmp_path,
        branch="agent/issue-42",
        base_ref="main",
        issue_number=42,
        active_labels=active_labels,
        issue_labels=issue_labels,
        source_description="worker branch",
        state_file=state_file,
    )

    assert pr_number == 101
    assert error is None
    assert gh.pr_view_calls == [101, 101, 101]
    events = query_events(state_file, kind="pr_closing_ref_unlinked", issue_number=42)
    assert len(events) == 1
    assert events[0]["payload"]["pr_number"] == 101
    assert events[0]["payload"]["linked_issue_numbers"] == [999]


def test_open_salvage_pr_no_unlinked_event_when_matched(tmp_path: Path) -> None:
    from _salvage_fixtures import _SalvageTestGitHub

    from charlie_work.workflow import _open_salvage_pr

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")
    config = OrchestratorConfig()
    active_labels, issue_labels = _salvage_labels(config)
    gh = _SalvageTestGitHub(repo_root=tmp_path, closing_issue_numbers=[42])

    pr_number, error, _closing_ref = _open_salvage_pr(
        gh=gh,
        config=config,
        repo_root=tmp_path,
        branch="agent/issue-42",
        base_ref="main",
        issue_number=42,
        active_labels=active_labels,
        issue_labels=issue_labels,
        source_description="worker branch",
        state_file=state_file,
    )

    assert pr_number == 101
    assert error is None
    events = query_events(state_file, kind="pr_closing_ref_unlinked", issue_number=42)
    assert events == []


def test_open_salvage_pr_no_unlinked_event_when_probe_fails(tmp_path: Path) -> None:
    from _salvage_fixtures import _SalvageTestGitHub

    from charlie_work.workflow import _open_salvage_pr

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")
    config = OrchestratorConfig()
    active_labels, issue_labels = _salvage_labels(config)
    gh = _SalvageTestGitHub(repo_root=tmp_path, pr_view_raises=True)

    pr_number, error, _closing_ref = _open_salvage_pr(
        gh=gh,
        config=config,
        repo_root=tmp_path,
        branch="agent/issue-42",
        base_ref="main",
        issue_number=42,
        active_labels=active_labels,
        issue_labels=issue_labels,
        source_description="worker branch",
        state_file=state_file,
    )

    assert pr_number == 101
    assert error is None
    events = query_events(state_file, kind="pr_closing_ref_unlinked", issue_number=42)
    assert events == []


def test_open_salvage_pr_skips_probe_under_dry_run(tmp_path: Path) -> None:
    from _salvage_fixtures import _SalvageTestGitHub

    from charlie_work.workflow import _open_salvage_pr

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")
    config = OrchestratorConfig()
    active_labels, issue_labels = _salvage_labels(config)
    gh = _SalvageTestGitHub(repo_root=tmp_path, pr_create_return=0)

    pr_number, _error, _closing_ref = _open_salvage_pr(
        gh=gh,
        config=config,
        repo_root=tmp_path,
        branch="agent/issue-42",
        base_ref="main",
        issue_number=42,
        active_labels=active_labels,
        issue_labels=issue_labels,
        source_description="worker branch",
        state_file=state_file,
    )

    assert pr_number == 0
    assert gh.pr_view_calls == []


def test_open_salvage_pr_logs_rewritten_event_when_validator_changes_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _salvage_fixtures import _SalvageTestGitHub

    from charlie_work.workflow import _open_salvage_pr

    def _fake_validate(
        body: str, issue_number: int, repo: str, gh: Any = None
    ) -> ValidationResult:
        return ValidationResult(
            body=f"Closes #{issue_number}\n\ncorrected",
            changed=True,
            findings=("closing reference rewritten",),
            target_issue_open=None,
        )

    monkeypatch.setattr(
        "charlie_work.dead_worker_sweep.effects_pr.validate_closing_reference", _fake_validate
    )

    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"events": []}), encoding="utf-8")
    config = OrchestratorConfig()
    active_labels, issue_labels = _salvage_labels(config)
    gh = _SalvageTestGitHub(repo_root=tmp_path, closing_issue_numbers=[42])

    pr_number, error, closing_ref = _open_salvage_pr(
        gh=gh,
        config=config,
        repo_root=tmp_path,
        branch="agent/issue-42",
        base_ref="main",
        issue_number=42,
        active_labels=active_labels,
        issue_labels=issue_labels,
        source_description="worker branch",
        state_file=state_file,
    )

    assert pr_number == 101
    assert error is None
    assert closing_ref is not None and closing_ref.changed is True
    assert gh.prs_created[0]["body"] == "Closes #42\n\ncorrected"
    events = query_events(state_file, kind="pr_closing_ref_rewritten", issue_number=42)
    assert len(events) == 1
    assert events[0]["payload"]["source"] == "worker branch"


def test_apply_fixes_salvage_logs_unlinked_event_on_mismatch(tmp_path: Path) -> None:
    from _reconcile_fixtures import (
        FakeGitHub,
        _issue,
        _setup_completed_worktree,
    )
    from _worktree_fixtures import _init_bare_remote_and_clone

    from charlie_work.reconcile import DriftItem, apply_fixes
    from charlie_work.state import empty_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 4200)

    config = OrchestratorConfig()

    class _FakeGitHubWithPrView(FakeGitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

        def pr_view(self, number: int, *, fields: str = "") -> dict[str, Any]:
            return {"closingIssuesReferences": [{"number": 999}]}

    gh = _FakeGitHubWithPrView(
        prs=[],
        issues=[_issue(4200, [config.labels.in_progress])],
        repo_root=repo_root,
        pr_create_return=4201,
    )

    drift = [
        DriftItem(
            kind="session_unpublished_work_salvaged",
            issue_number=4200,
            pr_number=None,
            detail="salvage",
            fix_actions=("push", "pr_create"),
            remove_labels=(config.labels.in_progress,),
            add_labels=(config.labels.pr_open,),
            branch=branch,
            base_branch="main",
        )
    ]

    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(empty_state()), encoding="utf-8")

    apply_fixes(gh, empty_state(), drift, config, state_path=state_path)

    events = query_events(state_path, kind="pr_closing_ref_unlinked", issue_number=4200)
    assert len(events) == 1
    assert events[0]["payload"]["pr_number"] == 4201
    assert events[0]["payload"]["linked_issue_numbers"] == [999]


def test_apply_fixes_salvage_no_unlinked_event_when_matched(tmp_path: Path) -> None:
    from _reconcile_fixtures import (
        FakeGitHub,
        _issue,
        _setup_completed_worktree,
    )
    from _worktree_fixtures import _init_bare_remote_and_clone

    from charlie_work.reconcile import DriftItem, apply_fixes
    from charlie_work.state import empty_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 4300)

    config = OrchestratorConfig()

    class _FakeGitHubWithPrView(FakeGitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

        def pr_view(self, number: int, *, fields: str = "") -> dict[str, Any]:
            return {"closingIssuesReferences": [{"number": 4300}]}

    gh = _FakeGitHubWithPrView(
        prs=[],
        issues=[_issue(4300, [config.labels.in_progress])],
        repo_root=repo_root,
        pr_create_return=4301,
    )

    drift = [
        DriftItem(
            kind="session_unpublished_work_salvaged",
            issue_number=4300,
            pr_number=None,
            detail="salvage",
            fix_actions=("push", "pr_create"),
            remove_labels=(config.labels.in_progress,),
            add_labels=(config.labels.pr_open,),
            branch=branch,
            base_branch="main",
        )
    ]

    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(empty_state()), encoding="utf-8")

    apply_fixes(gh, empty_state(), drift, config, state_path=state_path)

    events = query_events(state_path, kind="pr_closing_ref_unlinked", issue_number=4300)
    assert events == []


def test_apply_fixes_salvage_passes_corrected_body_to_pr_create(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from _reconcile_fixtures import (
        FakeGitHub,
        _issue,
        _setup_completed_worktree,
    )
    from _worktree_fixtures import _init_bare_remote_and_clone

    from charlie_work.reconcile import DriftItem, apply_fixes
    from charlie_work.state import empty_state

    remote, repo_root = _init_bare_remote_and_clone(tmp_path)
    worktree_path, branch = _setup_completed_worktree(repo_root, 4400)

    config = OrchestratorConfig()
    gh = FakeGitHub(
        prs=[],
        issues=[_issue(4400, [config.labels.in_progress])],
        repo_root=repo_root,
        pr_create_return=4401,
    )

    sentinel_body = "Closes #4400\n\nSENTINEL-BODY-FROM-VALIDATOR-4400"

    def _fake_validate(
        body: str, issue_number: int, repo: str, gh: Any = None
    ) -> ValidationResult:
        return ValidationResult(
            body=sentinel_body,
            changed=True,
            findings=("closing reference rewritten",),
            target_issue_open=None,
        )

    monkeypatch.setattr(
        "charlie_work.reconcile_salvage.validate_closing_reference", _fake_validate
    )

    drift = [
        DriftItem(
            kind="session_unpublished_work_salvaged",
            issue_number=4400,
            pr_number=None,
            detail="salvage",
            fix_actions=("push", "pr_create"),
            remove_labels=(config.labels.in_progress,),
            add_labels=(config.labels.pr_open,),
            branch=branch,
            base_branch="main",
        )
    ]

    apply_fixes(gh, empty_state(), drift, config)

    assert len(gh.prs_created) == 1
    assert gh.prs_created[0]["body"] == sentinel_body


def test_real_pr_view_accepts_fields_keyword() -> None:
    import inspect

    from charlie_work.github import GitHub

    sig = inspect.signature(GitHub.pr_view)
    assert "fields" in sig.parameters
    assert sig.parameters["fields"].kind in (
        inspect.Parameter.KEYWORD_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
    )
