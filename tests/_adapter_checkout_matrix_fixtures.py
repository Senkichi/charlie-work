"""Shared fixtures for the adapter checkout-failure and teardown matrices."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work import claude_code, devin_shell, launch_events
from charlie_work.host.fakes import FakeClock

NUMBER = 41
BRANCH = "agent/issue-41-x"
MODEL = "m-pin"
FIXED_UUID = uuid.UUID("12345678-1234-5678-1234-567812345678")
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def pin_launch_identity(monkeypatch: pytest.MonkeyPatch, fake_host: Any) -> None:
    """Pin the launch timestamp and session id every matrix case reads."""
    fake_host(clock=FakeClock(start=NOW))
    monkeypatch.setattr(uuid, "uuid4", lambda: FIXED_UUID)


def install_checkout(
    monkeypatch: pytest.MonkeyPatch,
    module: ModuleType,
    *,
    info: Any = None,
    raises: BaseException | None = None,
) -> list[tuple]:
    """Install the four checkout seams on the shared checkout phase.

    ``module`` stays in the signature so the matrix callers keep their shape;
    one phase patch covers both adapters. The returned list records remover
    calls as ``(name, args, kwargs)`` in call order. Creator calls either
    return ``info`` or raise ``raises``.
    """
    removals: list[tuple] = []

    def create(*args: Any, **kwargs: Any) -> Any:
        if raises is not None:
            raise raises
        return info

    def remove_worktree(*args: Any, **kwargs: Any) -> bool:
        removals.append(("remove_worktree", args, kwargs))
        return True

    def remove_review_checkout(*args: Any, **kwargs: Any) -> bool:
        removals.append(("remove_review_checkout", args, kwargs))
        return True

    monkeypatch.setattr(launch_checkout, "create_worktree", create)
    monkeypatch.setattr(launch_checkout, "create_review_checkout", create)
    monkeypatch.setattr(launch_checkout, "remove_worktree", remove_worktree)
    monkeypatch.setattr(launch_checkout, "remove_review_checkout", remove_review_checkout)
    return removals


def record_launch_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    """Record emit/write ordering while keeping the real Sidecar write."""
    calls: list[tuple] = []
    real_write = launch_events.write_launch_sidecar

    def emit(*args: Any, **kwargs: Any) -> None:
        calls.append(("emit", dict(kwargs)))

    def write(write: Any, path: Path, value: dict[str, Any]) -> None:
        calls.append(("write", path.name))
        real_write(write, path, value)

    monkeypatch.setattr(launch_events, "emit_launch_failed", emit)
    monkeypatch.setattr(launch_events, "write_launch_sidecar", write)
    return calls


def forbid_spawn(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> None:
    """Fail the test if a pre-spawn failure path unexpectedly reaches Popen."""

    def popen(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("popen_worker reached")

    monkeypatch.setattr(module, "popen_worker", popen)


class FakeLiveProcess:
    pid = 4242
    returncode = 0

    def poll(self) -> int:
        return 0

    def wait(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a launch function must not block on the Worker")

    communicate = wait


def launch(adapter: str, tmp_path: Path, *, mode: str, **overrides: Any) -> Any:
    """Call the real launch function for one adapter in worker or reviewer mode."""
    if mode not in {"worker", "reviewer"}:
        raise ValueError(f"unknown launch mode {mode!r}")
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"
    kwargs: dict[str, Any] = {"repo_root": repo_root, "sessions_dir": sessions_dir}
    if mode == "reviewer":
        kwargs.update({"review": True, "head_sha": "abc123"})
    kwargs.update(overrides)

    if adapter == "claude-code":
        return claude_code.launch_claude_worker(
            NUMBER,
            BRANCH,
            prompt_text="prompt",
            model_override=MODEL,
            **kwargs,
        )
    if adapter != "devin-shell":
        raise ValueError(f"unknown adapter {adapter!r}")

    create_prompt = bool(kwargs.pop("create_prompt", True))
    prompt_path = kwargs.pop("prompt_path", tmp_path / "prompt.md")
    if create_prompt:
        prompt_path.write_text("prompt", encoding="utf-8")
    return devin_shell.launch_devin_session(
        NUMBER,
        BRANCH,
        prompt_path,
        worker_model=MODEL,
        **kwargs,
    )
