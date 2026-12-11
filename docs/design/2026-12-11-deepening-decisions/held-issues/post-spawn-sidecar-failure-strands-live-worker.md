<!-- Held issue draft. Waits on: ADP-Q6, ADP-D1. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# A launch step that raises after a successful spawn leaves a live Worker untracked while dispatch reports the launch as failed

## Decision needed

When a step after a successful spawn fails (the Sidecar write, or the terminal-status watcher start), the launch function must still come back as a value. Two behaviours are possible:

- **(a) Keep the Worker.** Log the failure and return the success record with the pid. The dispatch result is `ok=True` and carries the pid, but no Sidecar exists, and `worker.iter_workers` enumerates Workers from Sidecars only, so stall detection, reaping and health classification would not see this Worker until something rewrites the Sidecar (nothing does today).
- **(b) Abort the launch (recommended).** Stop the spawned process without waiting, remove its writer marker, tear down the checkout the same way the pre-spawn error paths do, and return an error record with exactly one `launch_failed` (`error_class=internal`). The Issue goes back through the normal failed-launch handling and is redispatched on a later pass.

Recommendation: (b). It keeps the rule that a spawned Worker is either recorded in a Sidecar or stopped, and never both running and invisible. Option (a) trades one failure (a lost launch) for a worse one (a Worker that can push and open PRs with no Sidecar, so no reaper or stall check sees it). The cost of (b) is wasted Worker start-up time on a rare path. The Change section below implements (b); if the operator picks (a), rewrite Change and the test assertions accordingly.

Today, if the Sidecar write or the watcher start raises after `Popen` succeeded, the exception escapes the launch function while the spawned process keeps running. The adapter boundary turns the raise into `ok=False` with no pid and a `launch_failed` with `error_class=internal`. No Sidecar records the pid and process start time, so the Worker is invisible to `worker.iter_workers` and everything built on it. The trigger is the Windows rename lock documented in `atomic_write` (issue 2265) on the success-path Sidecar write, or a thread-start failure in the watcher. Rare, but the outcome is an orphaned Worker that can still push and open PRs.

## Evidence

- `claude_code.launch_claude_worker`, after `popen_worker` returns: `_get_process_start_time`, `start_terminal_status_watcher(...)` (no handler), `write_worktree_marker` (OSError swallowed), the issue 646 INFO line, then `return _write_record(sessions_dir, record)` (no handler for the success record).
- `devin_shell.launch_devin_session`, inside `if pid is not None and error is None:`: `maybe_start_terminal_status_watcher(...)` (no handler), `write_worktree_marker` (OSError swallowed), INFO line; then the final `_write_json(_sidecar_path(sessions_dir, issue_number), record.to_dict())` (no handler).
- `devin_review_resume.resume_exec_rejected_review`, after `popen_worker` returns: `maybe_start_terminal_status_watcher(...)` and `_write_json(_sidecar_path(reviews_dir, pr_number), replace(record, ...).to_dict())`, both with no handler.
- `atomic_write._replace_with_retry` re-raises `PermissionError` after `REPLACE_ATTEMPTS` (3) failed renames.
- `adapters._run_claude_code_adapter` / `_run_devin_shell_adapter` catch the raise and return `dispatch_results._launch_exc_result(...)`: `ok=False`, `pid=None`.
- `worker.iter_workers` builds the live Worker set from `read_session_records` and `read_worker_records`, that is, from Sidecars only.
- Docstrings: `launch_claude_worker` and `launch_devin_session` both say "Never raises"; `launch_devin_session` says the Sidecar is written before return so a later crash still leaves a durable record.
- Reproduced with a fake process (pid 4242) and a Sidecar writer that raises `PermissionError`: both launch functions raise after spawning.
- Inference, not run: the writer marker naming the live pid stays in the worktree, so a redispatch of the same Issue may be refused as a live foreign writer (issue 400 marker semantics).

## Cause

The post-spawn tail of each launch function is not guarded. Everything before `Popen` has an error path that tears down and returns an error record; everything after `Popen` assumes success, so any raise there leaves a running process with no Sidecar and an exception in place of a record.

## Change

Implements option (b).

- Add `src/charlie_work/launch_post_spawn.py` with one function, `abort_spawned_worker(pid: int, process_start_time: float | None, worktree_path: Path, session_id: str | None) -> None`:
  - Call `process_utils.kill_process_tree(pid, process_start_time)` through the module (`from charlie_work import process_utils`, then `process_utils.kill_process_tree(...)`, so tests can patch it). Never call `process.wait()` or `process.communicate()` (CLAUDE.md: Adapters must not block on Worker completion). Catch and log any exception from the kill at WARNING; never raise.
  - Remove the writer marker `worktree_path / config.WRITER_MARKER_FILENAME` only if its JSON `session_id` equals `session_id` (same rule as `worker.WorkerView._remove_writer_marker`); swallow `OSError` and `json.JSONDecodeError`.
- `src/charlie_work/claude_code.py`, `launch_claude_worker`: wrap everything from `start_terminal_status_watcher(...)` through the success `return _write_record(sessions_dir, record)` in `try`. On `except (OSError, RuntimeError) as exc`: call `abort_spawned_worker(process.pid, process_start_time, worktree.path, session_id)`, then `_teardown_on_launch_failure()`, then return `_write_record(sessions_dir, _error_record(...))` with the same arguments the spawn `except OSError` block passes, except `error=f"post-spawn launch step failed: {exc}"`, `error_class=launch_events.LAUNCH_ERR_INTERNAL`, and `pid=None`. `_write_record` writes an error record best-effort, so this return cannot raise.
- `src/charlie_work/devin_shell.py`, `launch_devin_session`: catch `(OSError, RuntimeError)` from `maybe_start_terminal_status_watcher(...)` and from the success-path `_write_json(...)` of the final record. On either: `abort_spawned_worker(pid, process_start_time, worktree.path, session_id)`, `_teardown_worktree()`, `_emit_launch_failed(launch_events.LAUNCH_ERR_INTERNAL, error)` with `error = f"post-spawn launch step failed: {exc}"`, and return the record rebuilt with `dataclasses.replace(record, pid=None, error=error, xdist_cap=None, uv_no_sync=None)`, its Sidecar written through `launch_events.write_launch_sidecar(_write_json, ...)`. Do not wrap `_write_json` globally (it also writes the review exec allow-list; `tests/test_devin_review_allowlist.py` pins that).
- `src/charlie_work/devin_review_resume.py`, `resume_exec_rejected_review`: catch `(OSError, RuntimeError)` from `maybe_start_terminal_status_watcher(...)` and the post-spawn `_write_json(...)`; on either, call `abort_spawned_worker(pid, start_time, checkout, <the session id passed to write_worktree_marker>)` and `return _fail(f"launch_failed: {exc}", error_class=launch_events.LAUNCH_ERR_INTERNAL)`. Do not tear down the review checkout there (the existing spawn-failure path in that function does not either).
- Exactly one `launch_failed` per aborted launch. Do not add an event kind, change `error_class` vocabulary, Sidecar file names, record field names, or the signatures of the launch functions.
- A foreign-adopted worktree must not be deleted: `_teardown_on_launch_failure` and `_teardown_worktree` already return early for it; keep using them.
- `src/charlie_work/claude_code.py` is at its file-size ratchet mark (1800 lines). Stay at or under it without editing `file_size_ratchet_baseline/`: condense the issue 773/1354 comment block above `start_terminal_status_watcher` and, if needed, factor the `_error_record` keyword arguments shared by the spawn `except` block and the new abort block into one local helper. `devin_shell.py` must stay under the 800-line cap.
- Invariants: errors from external processes come back as values; Adapters never block; Sidecar writes stay atomic via `atomic_write`; events go through `launch_events.emit_launch_failed`.

## Tests

Add `tests/test_post_spawn_launch_failure_stops_worker.py`. It fails today on both parameters (the launch function raises `PermissionError: [Errno 5] Access is denied: 'issue-41.json'`) and must pass after the fix.

```python
"""A launch step that fails after a successful spawn must stop the Worker and return an error value."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _devin_shell_fixtures import _fake_worktree

import charlie_work.process_utils as process_utils
from charlie_work import claude_code, devin_shell


class _LiveProcess:
    pid = 4242
    returncode = 0

    def poll(self) -> int:
        return 0  # lets the terminal-status watcher thread end at once

    def wait(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("adapter must not block on the Worker")

    communicate = wait


def _locked_sidecar_write(*args: Any, **kwargs: Any) -> None:
    raise PermissionError(5, "Access is denied", "issue-41.json")


@pytest.mark.parametrize("adapter", ["claude-code", "devin-shell"])
def test_post_spawn_sidecar_failure_stops_worker_and_returns_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, adapter: str
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    proc = _LiveProcess()
    killed: list[int] = []
    removed: list[Path] = []

    module = claude_code if adapter == "claude-code" else devin_shell
    monkeypatch.setattr(module, "create_worktree", lambda *a, **k: _fake_worktree(tmp_path, "b"))
    monkeypatch.setattr(module, "remove_worktree", lambda _r, path, **k: removed.append(path))
    monkeypatch.setattr(module, "popen_worker", lambda *a, **k: proc)
    monkeypatch.setattr(
        process_utils, "kill_process_tree", lambda pid, *a, **k: killed.append(pid) or [pid]
    )
    write_attr = "_write_json_atomic" if adapter == "claude-code" else "_write_json"
    monkeypatch.setattr(module, write_attr, _locked_sidecar_write)

    if adapter == "claude-code":
        record = claude_code.launch_claude_worker(
            41, "agent/issue-41", "prompt", repo_root=repo_root, sessions_dir=sessions_dir
        )
    else:
        prompt_path = tmp_path / "prompt.md"
        prompt_path.write_text("prompt", encoding="utf-8")
        record = devin_shell.launch_devin_session(
            41, "agent/issue-41", prompt_path, repo_root=repo_root, sessions_dir=sessions_dir
        )

    assert record.error is not None and "issue-41.json" in record.error
    assert record.pid is None
    assert killed == [proc.pid], "the spawned Worker was left running"
    assert removed, "the Worker's checkout was not torn down"
```

Also add a test for `devin_review_resume.resume_exec_rejected_review` with the same shape (fake `popen_worker` returning the fake process, its `_write_json` binding patched to raise `PermissionError`): it must return `False`, emit exactly one `launch_failed` with `error_class` `internal`, and record a kill of pid 4242. Build it on the fixtures the existing `tests/test_devin_review_resume*.py` files use.

No existing test pins the raise. Keep the launch, Sidecar, terminal-record, allow-list and ratchet suites green; if one fails, update its assertion, never delete or skip it.

## Out of scope

- The error-path Sidecar write (error records) and the double `launch_failed` it causes.
- Rewriting a missing Sidecar on a later pass, or any change to `worker.iter_workers`, the reaper or doctor.
- Splitting the launch functions into phases, or changing `atomic_write` retry behaviour.

Background: docs/design/2026-12-11-deepening-adapter-launch-phases.md (proposed design, not yet merged).
