from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .layout import worker_selection_answer_path
from .selection_answer import once_per_pass, settle_answer
from .subprocess_runner import run_captured

CI_FLEET_EXE_NAME = "ci-fleet.exe" if os.name == "nt" else "ci-fleet"
CI_FLEET_CONFIG = "ci-fleet.toml"
GIT_TIMEOUT_SECONDS = 30
SHADOW_STATUS_TIMEOUT_SECONDS = 60
SELECT_PROBE_TIMEOUT_SECONDS = 60

NO_EXECUTABLE = "no-executable"
DISABLED = "disabled"
NO_REPO = "no-repo"
NO_BASE = "no-base"
SELECTION_FULL = "selection-full"

SHADOW = "shadow"
ENFORCED = "enforced"

_GITHUB_REMOTE = re.compile(r"github\.com[:/]+([^/\s]+)/([^/\s]+?)(?:\.git)?/*$")


@dataclass(frozen=True)
class SelectionTarget:
    exe: Path
    repo: str
    base: str


@dataclass(frozen=True)
class SelectionUnavailable:
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class GateSelection:
    argv: tuple[str, ...]
    mode: str
    detail: str = ""


def ci_fleet_executable() -> Path | None:
    exe = Path(sys.executable).parent / CI_FLEET_EXE_NAME
    return exe if exe.is_file() else None


def selection_disabled(repo_root: Path) -> bool:
    try:
        data = tomllib.loads((repo_root / CI_FLEET_CONFIG).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    section = data.get("test_selection")
    return isinstance(section, dict) and section.get("enabled") is False


def repo_slug(repo_root: Path) -> str | None:
    remotes = run_captured(["git", "remote"], cwd=repo_root, timeout_seconds=GIT_TIMEOUT_SECONDS)
    if not remotes.ok:
        return None
    if "origin" not in remotes.stdout.split():
        return f"local/{repo_root.name}"
    url = run_captured(
        ["git", "remote", "get-url", "origin"],
        cwd=repo_root,
        timeout_seconds=GIT_TIMEOUT_SECONDS,
    )
    match = _GITHUB_REMOTE.search(url.stdout.strip()) if url.ok else None
    return f"{match.group(1)}/{match.group(2)}" if match else None


def selection_base(repo_root: Path, configured_base_ref: str) -> str | None:
    from .local_lane import local_base_branch
    from .worktree import _resolve_default_branch_ref

    base = configured_base_ref.strip()
    if not base:
        try:
            base = _resolve_default_branch_ref(repo_root)
        except RuntimeError:
            return None
    if base == "HEAD":
        return local_base_branch(repo_root)
    return base


def resolve_selection(
    repo_root: Path | None, *, configured_base_ref: str = "", base: str | None = None
) -> SelectionTarget | SelectionUnavailable:
    if repo_root is None:
        return SelectionUnavailable(NO_REPO, "no repository root")
    exe = ci_fleet_executable()
    if exe is None:
        return SelectionUnavailable(
            NO_EXECUTABLE, f"no {CI_FLEET_EXE_NAME} beside {sys.executable}"
        )
    if selection_disabled(repo_root):
        return SelectionUnavailable(DISABLED, f"{CI_FLEET_CONFIG} sets enabled = false")
    repo = repo_slug(repo_root)
    if repo is None:
        return SelectionUnavailable(NO_REPO, "origin is not a GitHub remote")
    resolved = base or selection_base(repo_root, configured_base_ref)
    if not resolved:
        return SelectionUnavailable(NO_BASE, "no base ref resolvable")
    return SelectionTarget(exe=exe, repo=repo, base=resolved)


def probe_selection(target: SelectionTarget, repo_root: Path) -> SelectionUnavailable | None:
    result = run_captured(
        [
            str(target.exe),
            "select",
            "--repo",
            target.repo,
            "--base",
            target.base,
            "--head",
            target.base,
            "--format",
            "json",
        ],
        cwd=repo_root,
        timeout_seconds=SELECT_PROBE_TIMEOUT_SECONDS,
    )
    if not result.ok or result.timed_out:
        return None
    try:
        verdict = json.loads(result.stdout)
    except (ValueError, RecursionError):
        return None
    if not isinstance(verdict, dict) or verdict.get("mode") != "full":
        return None
    reason = verdict.get("reason")
    return SelectionUnavailable(
        SELECTION_FULL,
        f"ci-fleet select answers full for an empty diff against {target.base} "
        f"(reason: {reason if isinstance(reason, str) and reason else 'none given'}), "
        "so that verdict holds for every change",
    )


def worker_selection(
    repo_root: Path | None,
    configured_base_ref: str,
    *,
    state_file: Path,
    payload: Mapping[str, object],
    probe: bool = True,
) -> SelectionTarget | None:
    if repo_root is None:
        return None
    key = (str(repo_root), configured_base_ref, probe, str(state_file))
    return once_per_pass(
        key,
        lambda: _resolve_and_report(
            repo_root, configured_base_ref, state_file=state_file, payload=payload, probe=probe
        ),
    )


def _resolve_and_report(
    repo_root: Path,
    configured_base_ref: str,
    *,
    state_file: Path,
    payload: Mapping[str, object],
    probe: bool,
) -> SelectionTarget | None:
    from .instrumentation import log_event

    baseline = worker_selection_answer_path(state_file.parent)
    selection = resolve_selection(repo_root, configured_base_ref=configured_base_ref)
    if isinstance(selection, SelectionTarget):
        unavailable = probe_selection(selection, repo_root) if probe else None
        if unavailable is None:
            settle_answer(baseline, None)
            return selection
        selection = unavailable
    if not settle_answer(baseline, (selection.reason, selection.detail)):
        return None
    fields = {**payload, "reason": selection.reason, "detail": selection.detail}
    if selection.reason == DISABLED:
        log_event(
            state_file,
            "worker_test_selection_disabled",
            fields,
            repo=repo_root.name,
            level="info",
        )
    else:
        log_event(
            state_file,
            "worker_test_selection_unavailable",
            fields,
            repo=repo_root.name,
            level="warning",
        )
    return None


def worker_command(target: SelectionTarget, runner: str, flags: str) -> str:
    return " ".join(
        [
            shlex.quote(target.exe.as_posix()),
            "test",
            "--repo",
            shlex.quote(target.repo),
            "--base",
            shlex.quote(target.base),
            "--context",
            "worker",
            "--",
            runner,
            flags,
        ]
    )


def shadow_window_met(exe: Path, repo: str, *, cwd: Path) -> bool:
    result = run_captured(
        [str(exe), "nightly", "shadow-status", "--repo", repo],
        cwd=cwd,
        timeout_seconds=SHADOW_STATUS_TIMEOUT_SECONDS,
    )
    return result.ok and not result.timed_out


def gate_argv(
    target: SelectionTarget, suite_argv: Sequence[str], *, head: str, shadow: bool
) -> list[str]:
    return [
        str(target.exe),
        "test",
        "--repo",
        target.repo,
        "--base",
        target.base,
        "--head",
        head,
        "--context",
        "gate",
        *(["--shadow"] if shadow else []),
        "--",
        *suite_argv,
    ]


def gate_selection(
    repo_root: Path, suite_argv: Sequence[str], *, head: str | None, base: str | None
) -> GateSelection:
    if not head or not base:
        return GateSelection(tuple(suite_argv), NO_BASE, "gate head or base unresolved")
    selection = resolve_selection(repo_root, base=base)
    if isinstance(selection, SelectionUnavailable):
        return GateSelection(tuple(suite_argv), selection.reason, selection.detail)
    shadow = not shadow_window_met(selection.exe, selection.repo, cwd=repo_root)
    argv = gate_argv(selection, suite_argv, head=head, shadow=shadow)
    return GateSelection(tuple(argv), SHADOW if shadow else ENFORCED)
