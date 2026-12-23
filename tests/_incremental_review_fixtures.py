from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from _claude_adapter_fixtures import _fake_worktree
from charlie_work.adapter_launch import checkout as launch_checkout
from charlie_work import claude_code
from charlie_work.tee_launch import TeeLaunchError

ROUND1_HEAD = "sha-r1"

ROUND1_PR_DIFF = (
    "diff --git a/one.py b/one.py\n"
    "--- a/one.py\n"
    "+++ b/one.py\n"
    "@@ -10,3 +10,3 @@\n"
    " line\n"
    "+added line\n"
    "-context\n"
    "diff --git a/two.py b/two.py\n"
    "--- a/two.py\n"
    "+++ b/two.py\n"
    "@@ -20,2 +20,2 @@\n"
    " alpha\n"
    " beta\n"
)

ROUND2_PR_DIFF = (
    "diff --git a/one.py b/one.py\n"
    "--- a/one.py\n"
    "+++ b/one.py\n"
    "@@ -40,3 +40,3 @@\n"
    " line\n"
    "+added line\n"
    "-context\n"
    "diff --git a/two.py b/two.py\n"
    "--- a/two.py\n"
    "+++ b/two.py\n"
    "@@ -30,2 +30,2 @@\n"
    " alpha\n"
    " beta\n"
    "diff --git a/three.py b/three.py\n"
    "--- /dev/null\n"
    "+++ b/three.py\n"
    "@@ -0,0 +1,1 @@\n"
    "+hello\n"
)

BASE_NOISE_COMPARE_DIFF = (
    "diff --git a/base_noise.txt b/base_noise.txt\n"
    "--- a/base_noise.txt\n"
    "+++ b/base_noise.txt\n"
    "@@ -1,1 +1,1 @@\n"
    "-old base line\n"
    "+new base line\n"
)


def round1_decision(*, head: str = ROUND1_HEAD) -> dict[str, object]:
    return {
        "decision": "request_changes",
        "summary": "round-1 summary text",
        "required_changes": ["round-1 finding: add null check"],
        "reviewed_head_sha": head,
    }


def plant_round1(
    decision_dir: Path,
    *,
    diff: str | None = ROUND1_PR_DIFF,
    head: str = ROUND1_HEAD,
) -> None:
    round_dir = decision_dir / "rounds" / "round-1"
    round_dir.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(round1_decision(head=head))
    (round_dir / "review-decision.json").write_text(payload, encoding="utf-8")
    (decision_dir / "review-decision.json").write_text(payload, encoding="utf-8")
    if diff is not None:
        (round_dir / "diff.patch").write_text(diff, encoding="utf-8")


def capture_real_review_launches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> list[dict[str, Any]]:
    captures: list[dict[str, Any]] = []
    real_launch = claude_code.launch_claude_worker

    def launch(*args: Any, **kwargs: Any) -> Any:
        record = real_launch(*args, **kwargs)
        captures.append({"kwargs": kwargs, "argv": tuple(record.command)})
        return record

    def no_spawn(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("test double: no reviewer process is spawned")

    monkeypatch.setattr("charlie_work.workflow.launch_claude_worker", launch)
    monkeypatch.setattr(
        launch_checkout,
        "create_review_checkout",
        lambda *_a, **_k: _fake_worktree(tmp_path, "review-checkout"),
    )
    monkeypatch.setattr(claude_code, "popen_worker", no_spawn)
    monkeypatch.setattr(
        claude_code,
        "launch_tee",
        lambda **_k: TeeLaunchError(error="test double: no tee splitter is spawned"),
    )
    return captures


def max_turns_in(argv: tuple[str, ...]) -> str:
    assert argv.count("--max-turns") == 1, argv
    return argv[argv.index("--max-turns") + 1]
