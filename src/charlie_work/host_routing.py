from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from .github import GitHubError, build_branch_issue_validator_from_issues
from .issue_linking import linked_issue_number

if TYPE_CHECKING:
    from .config import OrchestratorConfig


def issue_hosts(labels: Iterable[str], prefix: str) -> tuple[str, ...]:
    if not prefix:
        return ()
    folded = prefix.lower()
    hosts = {
        label[len(prefix) :].strip().lower()
        for label in labels
        if label.lower().startswith(folded)
    }
    return tuple(sorted(host for host in hosts if host))


def owned_here(labels: Iterable[str], config: OrchestratorConfig) -> bool:
    host = config.dispatch.host
    prefix = config.labels.host_prefix
    if host is None or not prefix:
        return True
    hosts = issue_hosts(labels, prefix)
    if not hosts:
        return config.dispatch.default_host
    return hosts == (host.strip().lower(),)


def owned_by_another_host(labels: Iterable[str], config: OrchestratorConfig) -> bool:
    host = config.dispatch.host
    prefix = config.labels.host_prefix
    if host is None or not prefix:
        return False
    hosts = issue_hosts(labels, prefix)
    if len(hosts) > 1:
        return False
    if not hosts:
        return not config.dispatch.default_host
    return hosts[0] != host.strip().lower()


def _label_names(item: Mapping[str, Any]) -> set[str]:
    return {str(label.get("name") or "") for label in item.get("labels") or []}


def foreign_issue_numbers(
    issues: Iterable[Mapping[str, Any]], config: OrchestratorConfig
) -> frozenset[int]:
    if config.dispatch.host is None:
        return frozenset()
    return frozenset(
        int(issue["number"])
        for issue in issues
        if issue.get("number") is not None and not owned_here(_label_names(issue), config)
    )


def local_issues(issues: list[dict[str, Any]], config: OrchestratorConfig) -> list[dict[str, Any]]:
    if config.dispatch.host is None:
        return issues
    return [issue for issue in issues if owned_here(_label_names(issue), config)]


def local_prs(app: Any, prs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    config = app.config
    if config.dispatch.host is None or not prs:
        return prs
    try:
        open_issues = app.gh.issue_list(state="open")
    except GitHubError:
        return prs if config.dispatch.default_host else []
    labels_by_issue = {
        int(issue["number"]): _label_names(issue)
        for issue in open_issues
        if issue.get("number") is not None
    }
    branch_issue_validator = build_branch_issue_validator_from_issues(open_issues)
    kept = []
    for pr in prs:
        number = linked_issue_number(
            pr,
            is_cross_repository=pr.get("isCrossRepository"),
            branch_prefix=config.dispatch.branch_prefix,
            branch_issue_validator=branch_issue_validator,
        )
        if owned_here(labels_by_issue.get(number, set()), config):
            kept.append(pr)
    return kept


def drop_foreign_findings(
    app: Any, findings: list[dict[str, Any]], remembered_prs: set[int]
) -> tuple[list[dict[str, Any]], dict[int, int]]:
    if app.config.dispatch.host is None:
        return findings, {}
    kept: list[dict[str, Any]] = []
    proven: dict[int, int] = {}
    labels_by_issue: dict[int, frozenset[str] | None] = {}
    for finding in findings:
        pr = finding.get("pr")
        issue = finding.get("issue")
        if isinstance(pr, int) and pr in remembered_prs:
            continue
        if not isinstance(issue, int) or isinstance(issue, bool):
            kept.append(finding)
            continue
        if issue not in labels_by_issue:
            try:
                view = app.gh.issue_view(issue)
            except (GitHubError, ValueError):
                view = None
            labels_by_issue[issue] = (
                frozenset(_label_names(view))
                if isinstance(view, dict)
                and view.get("number") == issue
                and isinstance(view.get("labels"), list)
                else None
            )
        labels = labels_by_issue[issue]
        if labels is not None and owned_by_another_host(labels, app.config):
            if isinstance(pr, int) and not isinstance(pr, bool):
                proven[pr] = issue
            continue
        kept.append(finding)
    return kept, proven
