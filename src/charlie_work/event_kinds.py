from __future__ import annotations

EXPECTED_OPERATIONAL_KINDS: frozenset[str] = frozenset(
    {
        "session_exited",
        "dispatch_stale",
        "runner_capacity_starved",
        "draft_pr_ready_held",
        "config_key_deprecated_read",
    }
)
