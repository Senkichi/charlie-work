from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from heartbeat_check import RepoInfo, Report

ARMABLE_RUNWAY_FLOOR_DEFAULT = 3
ARMED_LABEL = "automated-ready"
ARMABLE_GATING_LABELS: frozenset[str] = frozenset(
    {"blocked", "needs-design", "human-action", "question", "wontfix", "duplicate", "invalid"}
)
ARMABLE_PREVIEW_LIMIT = 8

try:
    from charlie_work.github_body_scan import parse_blockers
except ImportError:
    parse_blockers = None

try:
    from charlie_work.config_deprecations import DEPRECATED_CONFIG_KEYS
except ImportError:
    DEPRECATED_CONFIG_KEYS = None

_SELF_REPO_ROOT = Path(__file__).resolve().parent.parent

_hb: Any = None


def bind(heartbeat_check_module: Any) -> None:
    global _hb
    _hb = heartbeat_check_module


def _has_open_body_blocker(issue: dict[str, Any], open_numbers: set[int]) -> bool:
    if parse_blockers is None:
        return False
    return any(n in open_numbers for n in parse_blockers(issue.get("body") or ""))


def check_armable_backlog(
    report: Report,
    repo: RepoInfo,
    blocked_numbers: set[int] | None,
    blocked_err: str,
) -> None:
    check = f"armable-backlog {repo.slug}"
    if repo.local_issues_enabled:
        report.ok(check, _hb.LOCAL_ONLY_SKIP_DETAIL)
        return
    caveats: list[str] = []
    if blocked_err:
        caveats.append(f"blocked-issue lookup degraded: {blocked_err}")
    if parse_blockers is None:
        caveats.append("body-blocker gate degraded: charlie_work.github_body_scan unavailable")
    if DEPRECATED_CONFIG_KEYS is None and repo.repo_root.resolve() == _SELF_REPO_ROOT:
        caveats.append(
            "sweep-registry gate degraded: charlie_work.config_deprecations unavailable"
        )
    caveat = f" ({'; '.join(caveats)})" if caveats else ""
    args = [
        "issue",
        "list",
        "-R",
        repo.slug,
        "--state",
        "open",
        "--json",
        "number,labels,body",
        "--limit",
        str(_hb.ISSUE_LIST_LIMIT),
    ]
    ok, data, err = _hb.run_gh_json(args, repo.repo_root)
    if not ok:
        report.anom(check, f"{err}{caveat}")
        return

    open_numbers = {issue["number"] for issue in data}
    sweep_owned = (
        {entry.removal_issue for entry in DEPRECATED_CONFIG_KEYS}
        if DEPRECATED_CONFIG_KEYS is not None and repo.repo_root.resolve() == _SELF_REPO_ROOT
        else frozenset()
    )
    runway: list[int] = []
    active = 0
    gated = 0
    armable: list[int] = []
    for issue in data:
        number = issue["number"]
        names = {label["name"] for label in issue.get("labels", [])}
        if any(n.startswith("agent:") for n in names):
            active += 1
            continue
        is_blocked = blocked_numbers is not None and number in blocked_numbers
        if is_blocked or names & ARMABLE_GATING_LABELS:
            gated += 1
            continue
        if ARMED_LABEL in names:
            runway.append(number)
            continue
        if number in sweep_owned or _has_open_body_blocker(issue, open_numbers):
            gated += 1
            continue
        armable.append(number)

    cap = _hb.get_dispatch_cap(repo.config_path) if repo.config_path else None
    floor = cap if cap is not None else ARMABLE_RUNWAY_FLOOR_DEFAULT
    facts = (
        f"runway={len(runway)} floor={floor} armable={len(armable)} "
        f"active={active} gated={gated} open={len(data)}"
    )

    if len(runway) >= floor:
        report.ok(check, f"plenty armed; {facts}{caveat}")
    elif not armable:
        report.ok(
            check, f"runway thin but backlog genuinely empty of armable issues; {facts}{caveat}"
        )
    else:
        preview = sorted(armable)[:ARMABLE_PREVIEW_LIMIT]
        more = len(armable) - len(preview)
        suffix = f" (+{more} more)" if more > 0 else ""
        report.anom(
            check,
            f"runway thin ({len(runway)} < floor {floor}) while {len(armable)} "
            f"un-triaged armable issue(s) sit idle: {preview}{suffix} -- triage: "
            f"label each `{ARMED_LABEL}` or one of {sorted(ARMABLE_GATING_LABELS)}"
            f"; {facts}{caveat}",
        )
