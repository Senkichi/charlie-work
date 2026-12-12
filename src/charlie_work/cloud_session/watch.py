"""The local stand-in process for one cloud session.

The fleet tracks a worker by a local process: its pid, its log, its worktree
and the outcome file it leaves there. A cloud session has none of those on
the fleet host, so this process supplies them. It starts the session, waits
for the outcome the session pushes, brings the session's commits into the
local worktree, writes the outcome file a local worker would have written,
and exits. Nothing downstream of the launch needs to know the work ran
elsewhere.

Run as ``python -m charlie_work.cloud_session.watch`` with the worktree as
the working directory.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..atomic_write import write_json_atomic
from ..verified_no_changes import VERIFIED_NO_CHANGES_OUTCOME
from . import aux_branch, bootstrap, state
from .driver import ClaudeCloudRoutine, CloudDriver
from .outcome import OUTCOME_FILENAME, PROMPT_FILENAME, parse_outcome

EXIT_OK = 0
EXIT_START_FAILED = 3
EXIT_OUTCOME_INVALID = 4
EXIT_BRANCH = 5
EXIT_TIMEOUT = 6

# Log markers. The failure classifier keys on MARK_UNAVAILABLE to move the
# role chain off the cloud harness for a while.
MARK_UNAVAILABLE = "CLOUD_UNAVAILABLE"
MARK_OUTCOME_INVALID = "CLOUD_OUTCOME_INVALID"
MARK_TIMEOUT = "CLOUD_SESSION_TIMEOUT"

# Outcomes a session reports without pushing work: the local outcome file
# carries them as written, with no ``pr_created`` added.
_NO_PUSH_OUTCOMES = ("blocked", VERIFIED_NO_CHANGES_OUTCOME)

# Polls to wait for the work branch to show the head the outcome names. The
# session pushes its work first, so one extra poll covers replication lag.
HEAD_SETTLE_POLLS = 2


@dataclass(frozen=True)
class WatchConfig:
    issue_number: int
    branch: str
    worktree: Path
    sessions_dir: Path
    prompt_text: str
    local_outcome_filename: str = ".worker-outcome.json"
    poll_seconds: float = 60.0
    max_session_minutes: float = 120.0
    session_label: str = "fleet"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def release_session(
    sessions_dir: Path,
    issue_number: int,
    repo: Path,
    driver: CloudDriver,
    *,
    env: Mapping[str, str],
    log: Callable[[str], None] = print,
) -> state.CloudSessionState | None:
    """Stop the issue's recorded session if it never finished, and remove its branches.

    The single place a cloud session is let go of: the watcher calls it before
    starting a new attempt, and the fleet calls it when it reaps a dead
    watcher. Returns the recorded state (now finished), or None when the issue
    has none. Safe to call any number of times.
    """
    path = state.state_path(sessions_dir, issue_number)
    recorded = state.load(path)
    if recorded is None or recorded.finished:
        return recorded
    if recorded.session_id:
        sent = driver.send(recorded.session_id, bootstrap.STOP_TEXT, cwd=repo, env=env)
        log(f"cloud: stop sent to session {recorded.session_id} (delivered={sent})")
    aux_branch.delete_branch(repo, recorded.prompt_branch)
    aux_branch.delete_branch(repo, recorded.outcome_branch)
    finished = recorded.finish()
    state.save(path, finished)
    return finished


def _stop_earlier_session(
    cfg: WatchConfig, driver: CloudDriver, env: Mapping[str, str], log: Callable[[str], None]
) -> int:
    """Release any earlier session for this issue; return this launch's attempt number."""
    earlier = release_session(
        cfg.sessions_dir, cfg.issue_number, cfg.worktree, driver, env=env, log=log
    )
    return 1 if earlier is None else earlier.attempt + 1


def _write_local_outcome(cfg: WatchConfig, outcome: Mapping[str, object]) -> None:
    payload = dict(outcome)
    if payload.get("outcome") not in _NO_PUSH_OUTCOMES:
        payload.setdefault("pr_created", False)
    write_json_atomic(cfg.worktree / cfg.local_outcome_filename, payload)


def run(
    cfg: WatchConfig,
    driver: CloudDriver,
    *,
    env: Mapping[str, str],
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] = print,
) -> int:
    """Drive one cloud session to an outcome. Returns the process exit code."""
    repo = cfg.worktree
    attempt = _stop_earlier_session(cfg, driver, env, log)
    suffix = f"issue-{cfg.issue_number}-a{attempt}"
    prompt_branch = f"fleet-prompt/{suffix}"
    outcome_branch = f"fleet-outcome/{suffix}"
    path = state.state_path(cfg.sessions_dir, cfg.issue_number)

    try:
        aux_branch.push_head(repo, cfg.branch)
        start_head = aux_branch.remote_heads(repo, [cfg.branch]).get(cfg.branch)
        aux_branch.push_file_branch(
            repo,
            prompt_branch,
            PROMPT_FILENAME,
            bootstrap.build_prompt_file(
                cfg.prompt_text, branch=cfg.branch, outcome_branch=outcome_branch
            ),
        )
    except aux_branch.AuxBranchError as exc:
        log(f"{MARK_UNAVAILABLE}: could not publish the branch or the prompt: {exc}")
        return EXIT_BRANCH

    start = driver.start(
        bootstrap.build_fire_text(prompt_branch),
        cwd=repo,
        session_name=f"{cfg.session_label}-{suffix}",
        env=env,
    )
    if not start.ok:
        log(f"{MARK_UNAVAILABLE}: no cloud session was created (exit {start.returncode})")
        log(start.output)
        aux_branch.delete_branch(repo, prompt_branch)
        return EXIT_START_FAILED

    current = state.CloudSessionState(
        attempt=attempt,
        session_id=start.session_id,
        url=start.url,
        prompt_branch=prompt_branch,
        outcome_branch=outcome_branch,
        started_at=_now_iso(),
    )
    state.save(path, current)
    log(f"cloud: session {start.session_id or '(no id)'} started {start.url}")

    def finish(code: int) -> int:
        aux_branch.delete_branch(repo, prompt_branch)
        aux_branch.delete_branch(repo, outcome_branch)
        state.save(path, current.finish())
        return code

    def mirror_branch() -> str | None:
        """Fast-forward the worktree to the work branch; None, after logging, when it cannot."""
        try:
            return aux_branch.fast_forward(repo, cfg.branch)
        except aux_branch.AuxBranchError as exc:
            log(f"{MARK_OUTCOME_INVALID}: could not fast-forward the worktree: {exc}")
            return None

    deadline = monotonic() + cfg.max_session_minutes * 60
    unsettled = 0
    while True:
        try:
            heads = aux_branch.remote_heads(repo, [cfg.branch, outcome_branch])
        except aux_branch.AuxBranchError as exc:
            log(f"cloud: could not list remote branches, will retry: {exc}")
            heads = {}
        else:
            log(f"cloud: waiting, {cfg.branch} at {heads.get(cfg.branch, 'absent')[:12]}")

        if outcome_branch in heads:
            text = aux_branch.read_file_branch(repo, outcome_branch, OUTCOME_FILENAME)
            outcome = parse_outcome(text) if text is not None else None
            if outcome is None:
                log(f"{MARK_OUTCOME_INVALID}: {outcome_branch} holds no usable {OUTCOME_FILENAME}")
                return finish(EXIT_OUTCOME_INVALID)
            if outcome.get("outcome") == "blocked":
                _write_local_outcome(cfg, outcome)
                log(f"cloud: session reported blocked ({outcome.get('reason_kind')})")
                return finish(EXIT_OK)
            if outcome.get("outcome") == VERIFIED_NO_CHANGES_OUTCOME:
                if heads.get(cfg.branch) != start_head and mirror_branch() is None:
                    return finish(EXIT_BRANCH)
                _write_local_outcome(cfg, outcome)
                log(f"cloud: session reported {VERIFIED_NO_CHANGES_OUTCOME}")
                return finish(EXIT_OK)
            if heads.get(cfg.branch) == outcome["head_sha"]:
                head = mirror_branch()
                if head is None:
                    return finish(EXIT_BRANCH)
                _write_local_outcome(cfg, outcome)
                log(f"cloud: session completed at {head[:12]}")
                return finish(EXIT_OK)
            unsettled += 1
            if unsettled > HEAD_SETTLE_POLLS:
                log(
                    f"{MARK_OUTCOME_INVALID}: outcome names head {outcome['head_sha'][:12]} "
                    f"but {cfg.branch} is at {heads.get(cfg.branch, 'absent')[:12]}"
                )
                return finish(EXIT_OUTCOME_INVALID)

        if monotonic() >= deadline:
            sent = driver.send(start.session_id, bootstrap.STOP_TEXT, cwd=repo, env=env)
            log(
                f"{MARK_TIMEOUT}: no outcome after {cfg.max_session_minutes:g} minutes "
                f"(stop delivered={sent})"
            )
            return finish(EXIT_TIMEOUT)
        sleep(cfg.poll_seconds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="charlie_work.cloud_session.watch")
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--prompt-path", type=Path, required=True)
    parser.add_argument("--sessions-dir", type=Path, required=True)
    parser.add_argument("--local-outcome-filename", default=".worker-outcome.json")
    parser.add_argument("--poll-seconds", type=float, default=60.0)
    parser.add_argument("--max-session-minutes", type=float, default=120.0)
    parser.add_argument("--session-label", default="fleet")
    parser.add_argument("--trigger-id", required=True)
    parser.add_argument("--fire-token-env", required=True)
    parser.add_argument("--claude-command", nargs="+", default=["claude"])
    args = parser.parse_args(argv)

    cfg = WatchConfig(
        issue_number=args.issue,
        branch=args.branch,
        worktree=Path.cwd(),
        sessions_dir=args.sessions_dir,
        prompt_text=args.prompt_path.read_text(encoding="utf-8"),
        local_outcome_filename=args.local_outcome_filename,
        poll_seconds=args.poll_seconds,
        max_session_minutes=args.max_session_minutes,
        session_label=args.session_label,
    )

    def log(line: str) -> None:
        print(line, flush=True)

    driver = ClaudeCloudRoutine(args.trigger_id, args.fire_token_env, tuple(args.claude_command))
    return run(cfg, driver, env=os.environ, log=log)


if __name__ == "__main__":
    sys.exit(main())
