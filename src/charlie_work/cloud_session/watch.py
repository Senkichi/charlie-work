"""The local stand-in process for one cloud session.

The fleet tracks a worker by a local process: its pid, its log, its worktree
and the outcome file it leaves there. A cloud session has none of those on
the fleet host, so this process supplies them. It starts the session, waits
for the outcome the session pushes, brings the session's commits into the
local worktree, writes the outcome file a local worker would have written,
and exits. Nothing downstream of the launch needs to know the work ran
elsewhere.

Every failure ends as an exit code from the set below and a marker line in
the log; nothing escapes as a traceback. Exit codes:

- 0: the session's outcome was delivered to the worktree
- 3: no cloud session was created
- 4: the session's outcome was unusable or never matched the work branch
- 5: a branch could not be published or mirrored into the worktree
- 6: no outcome arrived before the deadline
- 7: this process failed on the host (an unwritable record or outcome file,
  an unreadable prompt, an unexpected error)

argparse exits 2 on a usage error. Run as
``python -m charlie_work.cloud_session.watch`` with the worktree as the
working directory.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..atomic_write import write_json_atomic
from ..verified_no_changes import VERIFIED_NO_CHANGES_OUTCOME
from . import aux_branch, bootstrap, state
from .driver import ClaudeCloudRoutine, CloudDriver, CloudStart
from .outcome import OUTCOME_FILENAME, PROMPT_FILENAME, parse_outcome

EXIT_OK = 0
EXIT_START_FAILED = 3
EXIT_OUTCOME_INVALID = 4
EXIT_BRANCH = 5
EXIT_TIMEOUT = 6
EXIT_WATCHER_ERROR = 7

# Log markers. The failure classifier keys on MARK_UNAVAILABLE to move the
# role chain off the cloud harness for a while, so only a failure to reach
# or prepare the cloud side (clearing and publishing the aux branches, the
# session start) carries it. The classifier reads only the end of the log, so
# ``_log_unavailable`` writes the marker line after any detail it echoes.
MARK_UNAVAILABLE = "CLOUD_UNAVAILABLE"
MARK_BRANCH_REJECTED = "CLOUD_BRANCH_REJECTED"
MARK_OUTCOME_INVALID = "CLOUD_OUTCOME_INVALID"
MARK_TIMEOUT = "CLOUD_SESSION_TIMEOUT"
MARK_WATCHER_ERROR = "CLOUD_WATCHER_ERROR"
MARK_STOP_UNDELIVERED = "CLOUD_STOP_UNDELIVERED"

# Outcomes a session reports without pushing work: the local outcome file
# carries them as written, with no ``pr_created`` added.
_NO_PUSH_OUTCOMES = ("blocked", VERIFIED_NO_CHANGES_OUTCOME)

# Polls to wait for the work branch to show the head the outcome names, or
# for the outcome branch to become readable. The session pushes its work
# first, so one extra poll covers replication lag.
HEAD_SETTLE_POLLS = 2

# How much of a failed start's echoed output reaches the log. The end is kept:
# a CLI's limit or error text is usually last.
ECHO_TAIL_CHARS = 1500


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


def _send_stop(driver: CloudDriver, session_id: str, repo: Path, env: Mapping[str, str]) -> bool:
    """True when the stop message was delivered, or when there is no session to stop."""
    if not session_id:
        return True
    try:
        return driver.send(session_id, bootstrap.STOP_TEXT, cwd=repo, env=env)
    except Exception:
        return False


def _log_unavailable(log: Callable[[str], None], reason: str, detail: str = "") -> None:
    """Log the last ``ECHO_TAIL_CHARS`` of ``detail``, then the unavailable marker line.

    The marker goes last so that neither a long echo nor a later log line can
    push it out of the end of the log, which is all the failure classifier
    reads: callers log nothing after it.
    """
    if detail:
        log(detail[-ECHO_TAIL_CHARS:])
    log(f"{MARK_UNAVAILABLE}: {reason}")


def _delete_branches(repo: Path, branches: Sequence[str], log: Callable[[str], None]) -> None:
    for branch in branches:
        if not aux_branch.delete_branch(repo, branch):
            log(f"cloud: could not delete branch {branch} on origin")


def _save_state(path: Path, record: state.CloudSessionState, log: Callable[[str], None]) -> bool:
    try:
        state.save(path, record)
    except OSError as exc:
        log(f"{MARK_WATCHER_ERROR}: could not write {path.name}: {exc}")
        return False
    return True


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
    watcher. Returns the recorded state, or None when the issue has none. The
    state comes back finished only once the stop was delivered (or none was
    needed) and the record was saved; otherwise it stays unfinished on disk
    and the next call tries again. Safe to call any number of times.
    """
    path = state.state_path(sessions_dir, issue_number)
    recorded = state.load(path)
    if recorded is None or recorded.finished:
        return recorded
    stopped = _send_stop(driver, recorded.session_id, repo, env)
    if not stopped:
        log(f"{MARK_STOP_UNDELIVERED}: session {recorded.session_id} may still be running")
    elif recorded.session_id:
        log(f"cloud: stop sent to session {recorded.session_id} (delivered=True)")
    _delete_branches(repo, (recorded.prompt_branch, recorded.outcome_branch), log)
    if not stopped:
        return recorded
    finished = recorded.finish()
    return finished if _save_state(path, finished, log) else recorded


def _stop_earlier_session(
    cfg: WatchConfig, driver: CloudDriver, env: Mapping[str, str], log: Callable[[str], None]
) -> int:
    """Release any earlier session for this issue; return this launch's attempt number."""
    earlier = release_session(
        cfg.sessions_dir, cfg.issue_number, cfg.worktree, driver, env=env, log=log
    )
    return 1 if earlier is None else earlier.attempt + 1


def _write_local_outcome(
    cfg: WatchConfig, outcome: Mapping[str, object], log: Callable[[str], None]
) -> bool:
    payload = dict(outcome)
    if payload.get("outcome") not in _NO_PUSH_OUTCOMES:
        payload.setdefault("pr_created", False)
    try:
        write_json_atomic(cfg.worktree / cfg.local_outcome_filename, payload)
    except OSError as exc:
        log(f"{MARK_WATCHER_ERROR}: could not write {cfg.local_outcome_filename}: {exc}")
        return False
    return True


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
    prompt_branch = f"{bootstrap.PROMPT_BRANCH_PREFIX}{suffix}"
    outcome_branch = f"fleet-outcome/{suffix}"
    aux_branches = (prompt_branch, outcome_branch)
    path = state.state_path(cfg.sessions_dir, cfg.issue_number)

    try:
        aux_branch.push_head(repo, cfg.branch)
        start_head = aux_branch.remote_heads(repo, [cfg.branch]).get(cfg.branch)
    except aux_branch.AuxBranchError as exc:
        log(f"{MARK_BRANCH_REJECTED}: could not publish {cfg.branch}: {exc}")
        return EXIT_BRANCH
    # The outcome branch is cleared because a stale one would be read as this
    # session's result. The prompt branch is published with force=True, so a
    # stale one cannot reject the push.
    if not aux_branch.delete_branch(repo, outcome_branch):
        _log_unavailable(log, f"could not clear {outcome_branch} before starting")
        return EXIT_BRANCH
    try:
        aux_branch.push_file_branch(
            repo,
            prompt_branch,
            PROMPT_FILENAME,
            bootstrap.build_prompt_file(
                cfg.prompt_text, branch=cfg.branch, outcome_branch=outcome_branch
            ),
            force=True,
        )
    except aux_branch.AuxBranchError as exc:
        _log_unavailable(log, "could not publish the prompt branch", str(exc))
        return EXIT_BRANCH

    try:
        start = driver.start(
            bootstrap.build_fire_text(prompt_branch),
            cwd=repo,
            session_name=f"{cfg.session_label}-{suffix}",
            env=env,
        )
    except Exception as exc:
        start = CloudStart(ok=False, output=f"{type(exc).__name__}: {exc}")
    if not start.ok:
        _delete_branches(repo, (prompt_branch,), log)
        _log_unavailable(
            log, f"no cloud session was created (exit {start.returncode})", start.output
        )
        return EXIT_START_FAILED

    current = state.CloudSessionState(
        attempt=attempt,
        session_id=start.session_id,
        url=start.url,
        prompt_branch=prompt_branch,
        outcome_branch=outcome_branch,
        started_at=_now_iso(),
    )
    if not _save_state(path, current, log):
        stopped = _send_stop(driver, start.session_id, repo, env)
        log(
            f"{MARK_WATCHER_ERROR}: session {start.session_id or '(no id)'} is running "
            f"unrecorded (stop delivered={stopped})"
        )
        _delete_branches(repo, aux_branches, log)
        return EXIT_WATCHER_ERROR
    log(f"cloud: session {start.session_id or '(no id)'} started {start.url}")

    def finish(code: int, *, stopped: bool = True) -> int:
        _delete_branches(repo, aux_branches, log)
        if stopped:
            _save_state(path, current.finish(), log)
        return code

    def mirror_branch() -> str | None:
        """Fast-forward the worktree to the work branch; None, after logging, when it cannot."""
        try:
            return aux_branch.fast_forward(repo, cfg.branch)
        except aux_branch.AuxBranchError as exc:
            log(f"{MARK_OUTCOME_INVALID}: could not fast-forward the worktree: {exc}")
            return None

    def complete(outcome: Mapping[str, object], summary: str) -> int:
        if not _write_local_outcome(cfg, outcome, log):
            return finish(EXIT_WATCHER_ERROR)
        log(summary)
        return finish(EXIT_OK)

    unsettled = 0

    def decide(heads: Mapping[str, str]) -> int | None:
        """The exit code once the outcome branch holds a usable outcome; None while unsettled."""
        nonlocal unsettled
        text = aux_branch.read_file_branch(repo, outcome_branch, OUTCOME_FILENAME)
        if text is None:
            problem = f"could not read {OUTCOME_FILENAME} from {outcome_branch}"
        else:
            outcome = parse_outcome(text)
            if outcome is None:
                log(f"{MARK_OUTCOME_INVALID}: {outcome_branch} holds no usable {OUTCOME_FILENAME}")
                return finish(EXIT_OUTCOME_INVALID)
            kind = outcome.get("outcome")
            if kind in _NO_PUSH_OUTCOMES:
                if heads.get(cfg.branch) != start_head and mirror_branch() is None:
                    return finish(EXIT_BRANCH)
                reason = f" ({outcome.get('reason_kind')})" if kind == "blocked" else ""
                return complete(outcome, f"cloud: session reported {kind}{reason}")
            if heads.get(cfg.branch) == outcome["head_sha"]:
                head = mirror_branch()
                if head is None:
                    return finish(EXIT_BRANCH)
                return complete(outcome, f"cloud: session completed at {head[:12]}")
            problem = (
                f"outcome names head {outcome['head_sha'][:12]} "
                f"but {cfg.branch} is at {heads.get(cfg.branch, 'absent')[:12]}"
            )
        unsettled += 1
        if unsettled > HEAD_SETTLE_POLLS:
            log(f"{MARK_OUTCOME_INVALID}: {problem}")
            return finish(EXIT_OUTCOME_INVALID)
        return None

    deadline = monotonic() + cfg.max_session_minutes * 60
    while True:
        try:
            heads = aux_branch.remote_heads(repo, [cfg.branch, outcome_branch])
        except aux_branch.AuxBranchError as exc:
            log(f"cloud: could not list remote branches, will retry: {exc}")
            heads = {}
        else:
            log(f"cloud: waiting, {cfg.branch} at {heads.get(cfg.branch, 'absent')[:12]}")

        if outcome_branch in heads:
            code = decide(heads)
            if code is not None:
                return code

        if monotonic() >= deadline:
            stopped = _send_stop(driver, start.session_id, repo, env)
            log(
                f"{MARK_TIMEOUT}: no outcome after {cfg.max_session_minutes:g} minutes "
                f"(stop delivered={stopped})"
            )
            return finish(EXIT_TIMEOUT, stopped=stopped)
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

    def log(line: str) -> None:
        print(line, flush=True)

    try:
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
        driver = ClaudeCloudRoutine(
            args.trigger_id, args.fire_token_env, tuple(args.claude_command)
        )
        return run(cfg, driver, env=os.environ, log=log)
    except Exception as exc:
        log(f"{MARK_WATCHER_ERROR}: {type(exc).__name__}: {exc}")
        log(traceback.format_exc().rstrip())
        return EXIT_WATCHER_ERROR


if __name__ == "__main__":
    sys.exit(main())
