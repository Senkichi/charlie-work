"""A recovery launch over an undecodable Sidecar seeds a zero counter, never raises.

Both launch functions seed the recovery dict's Signal-1 counter
(``inconclusive_probe_deferred_count``, issue 426) from the issue's existing
Sidecar before the checkout is created. A Sidecar whose bytes are not UTF-8
must read as "no counter" (0), exactly like a missing or non-JSON one: the
launch functions return errors as values and must not raise.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import _claude_adapter_fixtures as claude_fixtures
import _devin_shell_fixtures as devin_fixtures

from charlie_work import claude_code, devin_shell

ISSUE = 77
BRANCH = "agent/issue-77-x"
UNDECODABLE = b"\xff\xfe not utf-8 {"


def _launch(adapter: str, tmp_path: Path, calls: list[dict], monkeypatch: pytest.MonkeyPatch):
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    recovery = {"worker_pid": 999}
    if adapter == "claude-code":
        claude_fixtures._install_fake_create_worktree(monkeypatch, tmp_path, calls=calls)
        claude_fixtures._install_fake_popen_worker(monkeypatch)
        (sessions_dir / f"issue-{ISSUE}.claude.json").write_bytes(UNDECODABLE)
        return claude_code.launch_claude_worker(
            ISSUE,
            BRANCH,
            "prompt",
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            recovery=recovery,
        )
    devin_fixtures._install_fake_create_worktree(monkeypatch, tmp_path, calls=calls)
    devin_fixtures._install_fake_popen_worker(monkeypatch)
    (sessions_dir / f"issue-{ISSUE}.json").write_bytes(UNDECODABLE)
    prompt_path = tmp_path / "prompt.md"
    prompt_path.write_text("prompt", encoding="utf-8")
    return devin_shell.launch_devin_session(
        ISSUE,
        BRANCH,
        prompt_path,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        recovery=recovery,
    )


@pytest.mark.parametrize("adapter", ["claude-code", "devin-shell"])
def test_recovery_launch_over_undecodable_sidecar_seeds_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, adapter: str
) -> None:
    calls: list[dict] = []

    record = _launch(adapter, tmp_path, calls, monkeypatch)

    assert record.error is None and record.pid == 4242
    assert len(calls) == 1
    assert calls[0]["recovery"] == {"worker_pid": 999, "inconclusive_probe_deferred_count": 0}
