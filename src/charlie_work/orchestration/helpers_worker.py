from __future__ import annotations

from pathlib import Path
from typing import Any

from charlie_work.github import GitHubError
import charlie_work.workflow as _wf


def _branch_name(self, issue: dict[str, Any]) -> str:
    return f"{self.config.dispatch.branch_prefix}-{int(issue['number'])}-{_wf.slugify(str(issue.get('title') or 'work'))}"


def _summarize_worker(self, view, health, probe=None) -> dict[str, Any]:
    from charlie_work.claude_code import parse_claude_events
    from charlie_work.post_mortem import RealActivityProbe, _events_path_from_log

    repo = view.repo_key
    if not repo:
        try:
            repo = self.gh.name_with_owner()
        except GitHubError:
            repo = "unknown"

    tool_calls = None
    tokens = None
    cost_usd = None

    if view.adapter_kind == "claude-code":
        events_path = _events_path_from_log(Path(view.log_path))
        progress = parse_claude_events(events_path)
        if progress is not None:
            tool_calls = progress.tool_call_count
            tokens = progress.tokens
            cost_usd = progress.cost_usd

    budget_remaining = None
    if tokens is not None and self.config.watchdog.token_budget is not None:
        budget_remaining = max(0, self.config.watchdog.token_budget - tokens)
    elif cost_usd is not None and self.config.watchdog.cost_budget_usd is not None:
        budget_remaining = max(0, self.config.watchdog.cost_budget_usd - cost_usd)

    corroboration_latest_at: str | None = None
    corroboration_latest_source: str | None = None
    corroboration_fresh: bool | None = None
    if isinstance(probe, RealActivityProbe):
        latest_ts = probe.latest_timestamp
        corroboration_latest_at = latest_ts.isoformat() if latest_ts is not None else None
        corroboration_latest_source = probe.latest_source
        corroboration_fresh = probe.is_fresh(self.config.watchdog.stall_minutes)

    return {
        "repo": repo,
        "issue": view.issue_number,
        "adapter": view.adapter_kind,
        "health": health.value,
        "runtime_seconds": view.runtime_seconds(),
        "last_activity_at": view.last_activity_at,
        "last_corroborated_activity_at": corroboration_latest_at,
        "last_corroborated_activity_source": corroboration_latest_source,
        "corroboration_fresh": corroboration_fresh,
        "tool_calls": tool_calls,
        "tokens": tokens,
        "cost_usd": cost_usd,
        "budget_remaining": budget_remaining,
    }
