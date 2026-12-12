"""Post-checkout failure teardown matrix for both adapter launch functions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from _adapter_checkout_matrix_fixtures import (
    BRANCH,
    NUMBER,
    FakeLiveProcess,
    forbid_spawn,
    install_checkout,
    launch,
    pin_launch_identity,
    record_launch_events,
)

from charlie_work import atomic_write, claude_code, devin_shell
from charlie_work import process_utils
from charlie_work.attempt_resume import ResumedAttempt
from charlie_work.config import WRITER_MARKER_FILENAME
from charlie_work.tee_launch import TeeLaunchError
from charlie_work.worktree import ReworkMergeConflict, WorktreeInfo

STAGE_ROWS = [
    ("claude-code", "prompt_write", "prompt", "failed to write prompt file: "),
    ("claude-code", "render", "render", "command template rendering failed: "),
    ("devin-shell", "render", "render", "command template rendering failed: "),
    ("claude-code", "env", "env", "failed to prepare worker environment: "),
    ("devin-shell", "env", "env", "failed to prepare worker environment: "),
    ("claude-code", "tee", "spawn", "tee splitter failed"),
    ("claude-code", "spawn", "spawn", "failed to launch claude: "),
    ("devin-shell", "spawn", "spawn", "failed to launch devin: "),
    ("claude-code", "sidecar_write", "internal", "post-spawn Sidecar write failed: "),
    ("devin-shell", "sidecar_write", "internal", "post-spawn Sidecar write failed: "),
    (
        "devin-shell",
        "conflict_notice",
        "prompt",
        "failed to append rework conflict notice to prompt file: ",
    ),
    (
        "devin-shell",
        "resume_notice",
        "prompt",
        "failed to append attempt-resume notice to prompt file: ",
    ),
]
CHECKOUT_KINDS = ("fresh", "rework", "foreign_adopted", "reviewer")
TEARDOWN_CASES = [
    pytest.param(adapter, stage, error_class, prefix, kind, id=f"{adapter}-{stage}-{kind}")
    for adapter, stage, error_class, prefix in STAGE_ROWS
    for kind in CHECKOUT_KINDS
]


def _checkout_kind(
    kind: str, tmp_path: Path
) -> tuple[str, dict[str, Any], WorktreeInfo, list[tuple]]:
    repo_root = tmp_path / "repo"
    sessions_dir = tmp_path / "sessions"
    wt = tmp_path / "wt"
    wt.mkdir()
    foreign_adopted = kind == "foreign_adopted"
    info = WorktreeInfo(
        path=wt,
        branch=BRANCH,
        venv_junction=None,
        foreign_adopted=foreign_adopted,
    )
    if kind == "reviewer":
        review_checkouts = tmp_path / "rc"
        legacy_review_checkouts = tmp_path / "legacy"
        return (
            "reviewer",
            {
                "review_checkouts": review_checkouts,
                "legacy_review_checkouts": legacy_review_checkouts,
            },
            info,
            [
                (
                    "remove_review_checkout",
                    (repo_root, NUMBER),
                    {
                        "reviews_dir": sessions_dir,
                        "review_checkouts": review_checkouts,
                        "legacy_review_checkouts": legacy_review_checkouts,
                    },
                )
            ],
        )

    rework = kind in {"rework", "foreign_adopted"}
    expected = []
    if not foreign_adopted:
        expected = [
            (
                "remove_worktree",
                (repo_root, wt),
                {"force": True, "branch": None if rework else BRANCH},
            )
        ]
    return "worker", {"rework": rework}, info, expected


def _add_stage_notice(info: WorktreeInfo, stage: str) -> WorktreeInfo:
    if stage == "conflict_notice":
        return WorktreeInfo(
            path=info.path,
            branch=info.branch,
            venv_junction=info.venv_junction,
            foreign_adopted=info.foreign_adopted,
            rework_conflict=ReworkMergeConflict(
                base_branch="main",
                base_sha="0" * 40,
                conflicted_files=("a.py",),
            ),
        )
    if stage == "resume_notice":
        return WorktreeInfo(
            path=info.path,
            branch=info.branch,
            venv_junction=info.venv_junction,
            foreign_adopted=info.foreign_adopted,
            resumed_attempt=ResumedAttempt(
                ref="refs/charlie/attempts/issue-41/attempt-1",
                ref_kind="attempt",
                files=1,
                insertions=1,
            ),
        )
    return info


def _locked_success_sidecar(path: Path, value: dict[str, Any]) -> None:
    """Fail success-record writes while letting other JSON writes through."""
    if "error" in value and value["error"] is None:
        raise PermissionError(5, "denied", str(path))
    atomic_write.write_json_atomic(path, value)


def _prepare_stage(
    monkeypatch: pytest.MonkeyPatch,
    adapter: str,
    stage: str,
    module: Any,
    wt: Path,
    removals: list[tuple],
) -> tuple[dict[str, Any], dict[str, Any]]:
    overrides: dict[str, Any] = {}
    evidence: dict[str, Any] = {"kill_calls": [], "removal_counts_at_kill": []}

    if stage in {"prompt_write", "render", "env", "tee", "conflict_notice", "resume_notice"}:
        forbid_spawn(monkeypatch, module)
    if stage == "prompt_write":
        (wt / claude_code.PROMPT_FILENAME).mkdir()
    elif stage == "render":
        overrides["command_template"] = ("fake-cli", "{no_such_placeholder}")
    elif stage == "env":

        def sanitize_env(*args: Any, **kwargs: Any) -> Any:
            raise OSError("env denied")

        monkeypatch.setattr(module, "sanitize_env", sanitize_env)
    elif stage == "tee":
        overrides["tee_stream_json"] = True
        monkeypatch.setattr(
            claude_code,
            "launch_tee",
            lambda **kwargs: TeeLaunchError(error="tee splitter failed"),
        )
    elif stage == "spawn":

        def popen(*args: Any, **kwargs: Any) -> Any:
            raise OSError("no such binary")

        monkeypatch.setattr(module, "popen_worker", popen)
    elif stage == "sidecar_write":
        monkeypatch.setattr(module, "popen_worker", lambda *args, **kwargs: FakeLiveProcess())
        write_attr = "_write_json_atomic" if adapter == "claude-code" else "_write_json"
        monkeypatch.setattr(module, write_attr, _locked_success_sidecar)

        def kill_process_tree(pid: int, *args: Any, **kwargs: Any) -> list[int]:
            evidence["kill_calls"].append((pid, args, kwargs))
            evidence["removal_counts_at_kill"].append(len(removals))
            return [pid]

        monkeypatch.setattr(process_utils, "kill_process_tree", kill_process_tree)
    elif stage in {"conflict_notice", "resume_notice"}:
        overrides["create_prompt"] = False
    return overrides, evidence


@pytest.mark.parametrize(("adapter", "stage", "error_class", "prefix", "kind"), TEARDOWN_CASES)
def test_failure_after_checkout_tears_down_by_checkout_kind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_host: Any,
    adapter: str,
    stage: str,
    error_class: str,
    prefix: str,
    kind: str,
) -> None:
    pin_launch_identity(monkeypatch, fake_host)
    module = claude_code if adapter == "claude-code" else devin_shell
    mode, launch_kwargs, info, expected_removers = _checkout_kind(kind, tmp_path)
    info = _add_stage_notice(info, stage)
    removals = install_checkout(monkeypatch, module, info=info)
    calls = record_launch_events(monkeypatch)
    stage_overrides, evidence = _prepare_stage(
        monkeypatch, adapter, stage, module, info.path, removals
    )
    launch_kwargs.update(stage_overrides)

    record = launch(adapter, tmp_path, mode=mode, **launch_kwargs)

    emits = [value for kind_, value in calls if kind_ == "emit"]
    assert len(emits) == 1
    assert emits[0]["error_class"] == error_class
    assert record.error is not None
    assert record.error.startswith(prefix)
    assert record.pid is None
    assert removals == expected_removers
    if stage == "sidecar_write":
        assert len(evidence["kill_calls"]) == 1
        assert evidence["kill_calls"][0][0] == FakeLiveProcess.pid
        assert evidence["removal_counts_at_kill"] == [0]
        assert not (info.path / WRITER_MARKER_FILENAME).exists()
