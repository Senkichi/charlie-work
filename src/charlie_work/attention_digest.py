from __future__ import annotations

from pathlib import Path
from typing import Any

from .dead_worker_sweep.effects_sessions import _detect_stalled_sessions
from .notify import AttentionDigest, AttentionEntry, emit_digest


def _build_attention_digest(
    state_file: Path,
    health_transitions: dict[int, dict[str, Any]],
    repo: str,
    state_field: str = "health",
) -> AttentionDigest | None:
    if not health_transitions:
        return None

    from .state import load_state, save_state, state_lock
    from .state import utc_now

    entries: list[AttentionEntry] = []

    with state_lock(state_file):
        state = load_state(state_file)

        for issue_number, transition in health_transitions.items():
            current_health = transition["health"]

            issue_key = str(issue_number)
            issue_entry = state.get("issues", {}).get(issue_key, {})
            last_health = issue_entry.get(state_field)

            if last_health != current_health:
                entries.append(
                    AttentionEntry(
                        issue_number=issue_number,
                        adapter_kind=transition["adapter_kind"],
                        health=current_health,
                        previous_health=last_health,
                        last_log_line=transition.get("last_log_line"),
                        pid=transition.get("pid"),
                        terminal_tool=transition.get("terminal_tool"),
                        terminal_reason=transition.get("terminal_reason"),
                    )
                )

                state["issues"][issue_key] = {
                    **issue_entry,
                    state_field: current_health,
                }

        if entries:
            save_state(state_file, state)

    if not entries:
        return None

    return AttentionDigest(
        generated_at=utc_now(),
        repo=repo,
        transitions=tuple(entries),
    )


def _detect_stalled_sessions_for_notify(app: Any) -> list[dict[str, Any]]:
    if not app.config.notify.enabled:
        return []
    return _detect_stalled_sessions(app._layout.sessions_dir, app.config)


def _emit_attention_digest(
    app: Any,
    transitions: dict[int, dict[str, Any]],
    *,
    state_field: str = "health",
) -> None:
    if not transitions or not app.config.notify.enabled:
        return
    digest = _build_attention_digest(
        app.paths.state_file,
        transitions,
        repo=app.repo_root.name,
        state_field=state_field,
    )
    if digest:
        emit_digest(app._layout.notify, digest)


def _emit_stalled_session_digest(app: Any, stalled_entries: list[dict[str, Any]]) -> None:
    if not stalled_entries or not app.config.notify.enabled:
        return
    health_transitions: dict[int, dict[str, Any]] = {}
    for entry in stalled_entries:
        health_transitions[entry["issue"]] = {
            "adapter_kind": "unknown",
            "health": entry.get("health", "STALLED"),
            "last_log_line": None,
            "pid": entry.get("pid"),
            "terminal_tool": entry.get("terminal_tool"),
            "terminal_reason": entry.get("terminal_reason"),
        }
    _emit_attention_digest(app, health_transitions)
