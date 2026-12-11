<!-- Held issue draft. Waits on: ADP-Q5. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# The worker launch INFO line logs adapter=claude-code for api and opencode launches

## Decision needed

The `adapter=` field of the issue 646 `worker launch:` INFO line can mean one of two things for an `api` launch, which runs the same CLI binary as `claude-code`:

- **(a) Name the Adapter (recommended):** log `adapter_kind` (`claude-code`, `api`, `opencode`). This matches the Sidecar suffix (`issue-<n>.api.json`, `issue-<n>.opencode.json`), the terminal-record suffix, and the `devin-shell` line, which logs its own Adapter name.
- **(b) Name the CLI:** keep `claude-code` for `api` and log `opencode` only for `opencode`.

Recommendation: (a). The field is called `adapter`, the line exists to be joined with the exit-side census by session id, pid and worktree, and every other per-launch artefact keys on `adapter_kind`. Under (b) an `api` launch cannot be told apart from a `claude-code` launch in the log. No reader in `src/`, `scripts/`, `docs/` or `tests/` parses the string (grep); out-of-repo log searches for `adapter=claude-code` would stop counting `api` and `opencode` launches, which is the intended correction. The Change section implements (a).

Every successful `api` and `opencode` Worker or Reviewer launch logs `worker launch: adapter=claude-code ...`, because `claude_code.launch_claude_worker` hard-codes the Adapter name in the format string even though it receives `adapter_kind`. An operator reading the log to answer "which Adapters were running at this time" counts every `api` and `opencode` launch as `claude-code`. Diagnostics only: no state, event or Sidecar is affected.

## Evidence

- `claude_code.launch_claude_worker`: `logger.info("worker launch: adapter=claude-code issue=%s worktree=%s ...", issue_number, ...)`; `adapter_kind` is not passed.
- The same function uses `adapter_kind` for the Sidecar path (`_write_record` -> `_sidecar_path(..., record.adapter_kind)`) and for the terminal-record path (`worker_terminal_status_path(..., _sidecar_suffix(adapter_kind))`).
- `api_worker.py` and `opencode_worker.py` call `launch_claude_worker(..., adapter_kind="api")` and `adapter_kind="opencode"`.
- `devin_shell.launch_devin_session` logs `worker launch: adapter=devin-shell ...`.
- Reproduced with the test below: an `api` launch writes `issue-51.api.json` and logs `adapter=claude-code`.

## Cause

The log format string was written when `launch_claude_worker` served only the `claude-code` Adapter; the `api` and `opencode` Adapters later started delegating to it with `adapter_kind`, and the literal was never parameterised.

## Change

- In `src/charlie_work/claude_code.py`, `launch_claude_worker`: change the format string to `"worker launch: adapter=%s issue=%s worktree=%s pid=%s session_id=%s "` and pass `adapter_kind` as the first argument. Keep the rest of the line (field names, order, `xdist_cap`, `uv_no_sync`, `at=`) and the `charlie_work.claude_code` logger unchanged.
- Do not change `devin_shell.py`'s line, the Sidecar or terminal-record names, or any event.
- `src/charlie_work/claude_code.py` is at its file-size ratchet mark (1800 lines); this change adds one line. Keep `tests/test_file_size_ratchet.py` green without editing `file_size_ratchet_baseline/`; if needed, condense the issue 646 comment above the call by one line.

## Tests

Add `tests/test_launch_info_line_names_adapter.py`. The `api` and `opencode` parameters fail today and must pass after the fix; `claude-code` passes before and after.

```python
"""The issue 646 launch INFO line must name the Adapter that launched the Worker."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from _claude_adapter_fixtures import _install_fake_create_worktree, _install_fake_popen_worker

from charlie_work import claude_code


@pytest.mark.parametrize("adapter_kind", ["claude-code", "api", "opencode"])
def test_launch_info_line_names_the_adapter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    adapter_kind: str,
) -> None:
    _install_fake_create_worktree(monkeypatch, tmp_path)
    _install_fake_popen_worker(monkeypatch)
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    with caplog.at_level(logging.INFO, logger="charlie_work.claude_code"):
        record = claude_code.launch_claude_worker(
            51,
            "agent/issue-51",
            "prompt",
            repo_root=repo_root,
            sessions_dir=tmp_path / "sessions",
            adapter_kind=adapter_kind,
        )

    assert record.error is None and record.pid == 4242
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("worker launch:")]
    assert len(lines) == 1
    assert lines[0].startswith(f"worker launch: adapter={adapter_kind} issue=51 "), lines[0]
```

No existing test pins `adapter=claude-code` (grep of `tests/`).

## Out of scope

- Adding new fields to the line (for example a separate CLI name), or changing the `devin-shell` line.
- The stale comment that places `_log_worker_census` in `workflow.py` (it now lives in `dead_worker_sweep/effects_sessions.py`).
- Any restructuring of the launch functions.

Background: docs/design/2026-12-11-deepening-adapter-launch-phases.md (proposed design, not yet merged).
