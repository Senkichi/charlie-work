from __future__ import annotations

from pathlib import Path
from _field_list_lint import _find_gh_field_list_violations
from _script_loader import load_script_module
from _src_ast import parsed, source_files, source_text


def test_gh_field_lists_use_constants_no_inline_literals() -> None:
    import charlie_work.github as github_module

    expected_constants = {
        "ISSUE_LIST_FIELDS",
        "ISSUE_VIEW_FIELDS",
        "PR_LIST_FIELDS",
        "PR_VIEW_FIELDS",
        "PR_CHECKS_FIELDS",
        "LABEL_LIST_FIELDS",
        "RECONCILE_PR_FIELDS",
        "RECONCILE_ISSUE_FIELDS",
    }

    for const in expected_constants:
        assert hasattr(github_module, const), f"Missing constant: {const}"
        value = getattr(github_module, const)
        assert isinstance(value, str), f"{const} must be a string"
        assert value, f"{const} must not be empty"

    src_dir = Path(__file__).parent.parent / "src" / "charlie_work"
    violations: list[tuple[str, int, str]] = []

    for py_file in source_files(src_dir):
        if py_file.name == "github.py":
            continue
        if "--json" not in source_text(py_file):
            continue
        try:
            tree = parsed(py_file)
        except (OSError, SyntaxError):
            continue

        violations.extend(_find_gh_field_list_violations(tree, py_file))

    if violations:
        violation_msg = "\n".join(
            f"  {file}:{line}: {repr(literal)}" for file, line, literal in violations
        )
        raise AssertionError(
            f"Found {len(violations)} field list string literal(s) in gh.run() calls that should use constants:\n"
            f"{violation_msg}\n"
            f"Use the constants from github.py instead (e.g., ISSUE_LIST_FIELDS)."
        )


def test_fake_github_payloads_align_with_field_constants() -> None:
    import charlie_work.github as github_module

    pr_list_fields = set(github_module.PR_LIST_FIELDS.split(","))
    issue_list_fields = set(github_module.ISSUE_LIST_FIELDS.split(","))
    reconcile_pr_fields = set(github_module.RECONCILE_PR_FIELDS.split(","))
    reconcile_issue_fields = set(github_module.RECONCILE_ISSUE_FIELDS.split(","))

    fakes_path = Path(__file__).parent / "_fakes_github.py"
    fakes_module = load_script_module(fakes_path, "_fakes_github")

    MainFakeGitHub = fakes_module.FakeGitHub
    fake_gh = MainFakeGitHub()

    pr_keys = set(fake_gh.prs[0].keys())
    extra_pr_keys = pr_keys - pr_list_fields
    assert not extra_pr_keys, (
        f"FakeGitHub.prs[0] has keys not in PR_LIST_FIELDS: {extra_pr_keys}. "
        f"Either remove these keys from the fake or add them to PR_LIST_FIELDS."
    )

    issue_keys = set(fake_gh.issues[0].keys())
    extra_issue_keys = issue_keys - issue_list_fields
    assert not extra_issue_keys, (
        f"FakeGitHub.issues[0] has keys not in ISSUE_LIST_FIELDS: {extra_issue_keys}. "
        f"Either remove these keys from the fake or add them to ISSUE_LIST_FIELDS."
    )

    test_reconcile_path = Path(__file__).parent / "test_reconcile.py"
    test_reconcile = load_script_module(test_reconcile_path, "test_reconcile")

    _pr = test_reconcile._pr
    _issue = test_reconcile._issue

    sample_pr = _pr(1, "OPEN")
    pr_keys = set(sample_pr.keys())
    extra_pr_keys = pr_keys - reconcile_pr_fields
    assert not extra_pr_keys, (
        f"test_reconcile._pr has keys not in RECONCILE_PR_FIELDS: {extra_pr_keys}. "
        f"Either remove these keys from the fake or add them to RECONCILE_PR_FIELDS."
    )

    sample_issue = _issue(1, [])
    issue_keys = set(sample_issue.keys())
    extra_issue_keys = issue_keys - reconcile_issue_fields
    assert not extra_issue_keys, (
        f"test_reconcile._issue has keys not in RECONCILE_ISSUE_FIELDS: {extra_issue_keys}. "
        f"Either remove these keys from the fake or add them to RECONCILE_ISSUE_FIELDS."
    )
