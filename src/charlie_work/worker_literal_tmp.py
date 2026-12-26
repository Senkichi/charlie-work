from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from .claude_code import iter_claude_events
from .state import load_state, state_lock

if TYPE_CHECKING:
    from .worker import WorkerView
    from .write_gate import WriteGate


_LITERAL_TMP_PATH = re.compile(r"(?<![\w$}.~/])/tmp(?![\w.-])")


def literal_tmp_shell_commands(events_source: Path | str) -> list[str]:
    hits: list[str] = []
    try:
        path = events_source if isinstance(events_source, Path) else Path(events_source)
    except (TypeError, ValueError):
        return hits
    for event in iter_claude_events(path):
        if event.get("type") != "assistant":
            continue
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tool_input = block.get("input")
            command = tool_input.get("command") if isinstance(tool_input, dict) else None
            if isinstance(command, str) and _LITERAL_TMP_PATH.search(command):
                hits.append(command)
    return hits


def emit_literal_tmp_path_warning(
    state_file: Path, worker: "WorkerView", write_gate: "WriteGate"
) -> None:
    from .claude_code import CLAUDE_RECORD_KINDS

    if worker.adapter_kind not in CLAUDE_RECORD_KINDS:
        return
    tmp_commands = literal_tmp_shell_commands(worker.log_path)
    if not tmp_commands:
        return
    with state_lock(state_file):
        state = load_state(state_file)
        state = write_gate.append_event(
            state,
            "worker_literal_tmp_path",
            {
                "issue_number": worker.issue_number,
                "adapter_kind": worker.adapter_kind,
                "pid": worker.pid,
                "log_path": worker.log_path,
                "command_count": len(tmp_commands),
                "commands": [c[:300] for c in tmp_commands[:3]],
            },
            level="warning",
        )
        write_gate.save_state(state)
