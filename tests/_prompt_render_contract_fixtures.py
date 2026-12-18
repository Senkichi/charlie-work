"""Pinned prompt-render key sets shared by the prompt-template contract tests."""

from __future__ import annotations

REVIEW_MD_SUPPLIED_KEYS = {
    "pr_number",
    "pr_title",
    "pr_url",
    "issue_number",
    "issue_title",
    "issue_url",
    "pr_json_path",
    "diff_path",
    "janitor_section",
    "test_adequacy_section",
    "static_probe_section",
    "series_units_section",
    "production_caller_rule",
    "diff_size_section",
    "ci_status_section",
    "collect_gate_exemption_section",
    "over_cap_section",
    "attachment_budget_section",
    "prior_review_section",
    "incremental_review_procedure",
}

REVIEW_LOCAL_MD_SUPPLIED_KEYS = {
    "pr_number",
    "issue_number",
    "issue_title",
    "branch_name",
    "head_sha",
    "base_ref",
    "pr_json_path",
    "diff_path",
    "diff_size_section",
    "janitor_section",
    "test_adequacy_section",
    "static_probe_section",
    "series_units_section",
    "production_caller_rule",
    "over_cap_section",
    "attachment_budget_section",
    "prior_review_section",
    "incremental_review_procedure",
}
