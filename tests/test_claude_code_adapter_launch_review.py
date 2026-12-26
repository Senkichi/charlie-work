from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from _claude_adapter_fixtures import (
    _fake_claude_script,
    _init_real_repo,
    _repo_head_sha,
)

from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work.adapter_launch import spawned as spawned_phase
from charlie_work import claude_code
from charlie_work.worktree import WorktreeInfo
from charlie_work.config import (
    ClaudeCodeConfig,
    OrchestratorConfig,
    ReviewDispatchConfig,
    ReviewerRoleConfig,
)
from charlie_work.claude_code import (
    launch_claude_worker,
    _review_effort_arm,
)


def test_launch_claude_worker_review_uses_isolated_checkout_not_worker_worktree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    branch = "agent/issue-500-fix"
    head_sha = _repo_head_sha(repo_root)

    from charlie_work.worktree import create_worktree

    worker_info = create_worktree(
        repo_root, branch, base_ref="HEAD", worktrees_dir=tmp_path / "worktrees"
    )
    worker_marker = worker_info.path / "worker-in-progress.txt"
    worker_marker.write_text("do not touch\n", encoding="utf-8")

    def _forbid_create_worktree(*_args, **_kwargs):
        raise AssertionError(
            "review=True must never call create_worktree — it must use "
            "create_review_checkout instead"
        )

    monkeypatch.setattr(launch_checkout, "create_worktree", _forbid_create_worktree)

    record = launch_claude_worker(
        500,
        branch,
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=_fake_claude_script(tmp_path),
        review=True,
        head_sha=head_sha,
    )

    assert record.ok, record.error
    review_path = Path(record.worktree_path)
    assert review_path != worker_info.path
    assert review_path.parent == sessions_dir

    assert worker_info.path.exists()
    assert worker_marker.exists()
    assert worker_marker.read_text(encoding="utf-8") == "do not touch\n"


def test_launch_claude_worker_review_defaults_to_read_only_permission_mode(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)

    record = launch_claude_worker(
        501,
        "agent/issue-501-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        review=True,
        head_sha=head_sha,
    )

    assert "--permission-mode" in record.command
    mode_index = record.command.index("--permission-mode")
    assert record.command[mode_index + 1] == "plan"
    assert "acceptEdits" not in record.command


def test_launch_claude_worker_review_ignores_caller_command_template_override(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)

    operator_worker_override = ("claude", "-p", "--permission-mode", "acceptEdits")

    record = launch_claude_worker(
        504,
        "agent/issue-504-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        review=True,
        head_sha=head_sha,
        command_template=operator_worker_override,
    )

    assert "--permission-mode" in record.command
    mode_index = record.command.index("--permission-mode")
    assert record.command[mode_index + 1] == "plan"
    assert "acceptEdits" not in record.command


def test_launch_claude_worker_review_pins_configured_model_by_default(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)

    record = launch_claude_worker(
        502,
        "agent/issue-502-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        review=True,
        head_sha=head_sha,
    )

    assert "--model" in record.command
    idx = record.command.index("--model")
    assert record.command[idx + 1] == claude_code._DEFAULT_CLAUDE_MODEL


def test_launch_claude_worker_review_pins_max_turns_override(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)

    record = launch_claude_worker(
        1439,
        "agent/issue-1439-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=_fake_claude_script(tmp_path),
        review=True,
        head_sha=head_sha,
        max_turns_override=120,
    )

    assert record.ok, record.error
    assert record.command.count("--max-turns") == 1
    idx = record.command.index("--max-turns")
    assert record.command[idx + 1] == "120"
    assert record.command[idx + 1] != str(ReviewDispatchConfig().review_max_turns)


def test_launch_claude_worker_review_max_turns_override_none_uses_config_default(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)
    config = OrchestratorConfig(
        review_dispatch=ReviewDispatchConfig(review_max_turns=25),
    )

    record = launch_claude_worker(
        1440,
        "agent/issue-1440-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=_fake_claude_script(tmp_path),
        review=True,
        head_sha=head_sha,
        config=config,
        max_turns_override=None,
    )

    assert record.ok, record.error
    assert record.command.count("--max-turns") == 1
    idx = record.command.index("--max-turns")
    assert record.command[idx + 1] == "25"


def test_launch_claude_worker_review_uses_review_effort_when_set(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)
    config = OrchestratorConfig(
        claude_code=ClaudeCodeConfig(effort="low"),
        reviewer=ReviewerRoleConfig(effort="high"),
    )

    record = launch_claude_worker(
        503,
        "agent/issue-503-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        review=True,
        head_sha=head_sha,
        config=config,
    )

    assert record.command.count("--effort") == 1
    idx = record.command.index("--effort")
    assert record.command[idx + 1] == "high"


def test_launch_claude_worker_review_falls_back_to_claude_code_effort_when_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "reviews"
    config = OrchestratorConfig(
        claude_code=ClaudeCodeConfig(effort="medium"),
        reviewer=ReviewerRoleConfig(effort=""),
    )

    def fake_create_review_checkout(
        repo_root: Path, pr_number: int, head_sha: str, *, reviews_dir: Path
    ) -> WorktreeInfo:
        checkout_path = reviews_dir / f"pr-{pr_number}"
        checkout_path.mkdir(parents=True, exist_ok=True)
        return WorktreeInfo(path=checkout_path, branch=head_sha, venv_junction=None)

    monkeypatch.setattr(launch_checkout, "create_review_checkout", fake_create_review_checkout)
    monkeypatch.setattr(
        claude_code, "popen_worker", lambda *args, **kwargs: SimpleNamespace(pid=4242)
    )

    record = launch_claude_worker(
        504,
        "agent/issue-504-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        review=True,
        head_sha="a" * 40,
        config=config,
    )

    assert record.command.count("--effort") == 1
    idx = record.command.index("--effort")
    assert record.command[idx + 1] == "medium"


def test_launch_claude_worker_review_experiment_treatment_pins_review_effort(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)
    config = OrchestratorConfig(
        claude_code=ClaudeCodeConfig(effort="low"),
        reviewer=ReviewerRoleConfig(effort="high", effort_experiment_fraction=1.0),
    )

    record = launch_claude_worker(
        601,
        "agent/issue-601-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        review=True,
        head_sha=head_sha,
        config=config,
    )

    assert record.command.count("--effort") == 1
    idx = record.command.index("--effort")
    assert record.command[idx + 1] == "high"


def test_launch_claude_worker_review_experiment_control_falls_back(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)
    pr_number = 602
    tiny_fraction = 1e-9
    assert _review_effort_arm(pr_number, tiny_fraction, "") is False
    config = OrchestratorConfig(
        claude_code=ClaudeCodeConfig(effort="low"),
        reviewer=ReviewerRoleConfig(effort="high", effort_experiment_fraction=tiny_fraction),
    )

    record = launch_claude_worker(
        pr_number,
        "agent/issue-602-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        review=True,
        head_sha=head_sha,
        config=config,
    )

    assert record.command.count("--effort") == 1
    idx = record.command.index("--effort")
    assert record.command[idx + 1] == "low"


def test_launch_claude_worker_review_uses_resolved_review_effort_passthrough(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "reviews"
    config = OrchestratorConfig(
        claude_code=ClaudeCodeConfig(effort="low"),
        reviewer=ReviewerRoleConfig(effort="high", effort_experiment_fraction=1.0),
    )

    def fake_create_review_checkout(
        repo_root: Path, pr_number: int, head_sha: str, *, reviews_dir: Path
    ) -> WorktreeInfo:
        checkout_path = reviews_dir / f"pr-{pr_number}"
        checkout_path.mkdir(parents=True, exist_ok=True)
        return WorktreeInfo(path=checkout_path, branch=head_sha, venv_junction=None)

    monkeypatch.setattr(launch_checkout, "create_review_checkout", fake_create_review_checkout)
    monkeypatch.setattr(
        claude_code, "popen_worker", lambda *args, **kwargs: SimpleNamespace(pid=4242)
    )

    record = launch_claude_worker(
        603,
        "agent/issue-603-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        review=True,
        head_sha="a" * 40,
        config=config,
        resolved_review_effort="medium",
    )

    assert record.command.count("--effort") == 1
    idx = record.command.index("--effort")
    assert record.command[idx + 1] == "medium"


def test_launch_claude_worker_review_missing_head_sha_returns_error_record(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"

    record = launch_claude_worker(
        503,
        "agent/issue-503-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        review=True,
        head_sha=None,
    )

    assert not record.ok
    assert record.pid is None
    assert "head_sha" in record.error


def test_launch_claude_worker_review_prompt_write_failure_tears_down_checkout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)

    original_write_text = Path.write_text

    def failing_write_text(self, content, encoding=None, errors=None):
        if self.name == ".orchestrator-prompt.md":
            raise OSError("Mock prompt write failure")
        return original_write_text(self, content, encoding=encoding, errors=errors)

    monkeypatch.setattr(Path, "write_text", failing_write_text)

    record = launch_claude_worker(
        504,
        "agent/issue-504-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=_fake_claude_script(tmp_path),
        review=True,
        head_sha=head_sha,
    )

    assert not record.ok
    assert "failed to write prompt file" in record.error

    checkout_path = sessions_dir / "pr-504"
    assert not checkout_path.exists()
    result = subprocess.run(
        ["git", "worktree", "list", "--porcelain"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    assert str(checkout_path) not in result.stdout


def test_launch_claude_worker_review_writes_terminal_status_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from charlie_work.process_utils import (
        find_worker_terminal_status,
        worker_terminal_status_path,
    )

    repo_root = tmp_path / "repo"
    _init_real_repo(repo_root)
    sessions_dir = tmp_path / "reviews"
    head_sha = _repo_head_sha(repo_root)

    watcher_threads: list[threading.Thread] = []
    real_start_watcher = spawned_phase.start_terminal_status_watcher

    def _capturing_start_watcher(*args, **kwargs):
        thread = real_start_watcher(*args, **kwargs)
        watcher_threads.append(thread)
        return thread

    monkeypatch.setattr(spawned_phase, "start_terminal_status_watcher", _capturing_start_watcher)

    record = launch_claude_worker(
        1354,
        "agent/issue-1354-fix",
        "prompt text",
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        command_template=_fake_claude_script(tmp_path),
        review=True,
        head_sha=head_sha,
    )

    assert record.ok, record.error
    assert record.pid is not None
    assert len(watcher_threads) == 1, (
        "review=True launch did not start exactly one terminal-status watcher "
        "-- the `if not review:` guard may have been reintroduced"
    )

    watcher = watcher_threads[0]
    watcher.join(timeout=60.0)
    assert not watcher.is_alive(), "terminal-status watcher thread did not finish within 60s"

    expected_path = worker_terminal_status_path(sessions_dir, 1354, "claude")
    assert expected_path.exists(), (
        f"review=True launch did not write a terminal-status record at "
        f"{expected_path} -- the start_terminal_status_watcher guard "
        f"(`if not review:`) may have been reintroduced"
    )

    payload = find_worker_terminal_status(sessions_dir, 1354)
    assert payload is not None, "terminal-status record vanished after appearing"
    assert payload["pid"] == record.pid
    assert payload["exit_code"] == 0
