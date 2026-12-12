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
- 8: release-only mode could not tell the recorded session to stop, or could
  not record it as finished; the record stays open for the next attempt

argparse exits 2 on a usage error. Run as
``python -m charlie_work.cloud_session.watch`` with the worktree as the
working directory. With ``--release-only`` it instead stops the issue's
recorded session and removes its branches, from any directory: the fleet
starts that process when it reaps a watcher that died before its session
finished, naming that session with ``--expect-session`` and ``--expect-attempt``.
Release-only exits 0 when the session was released, when there is none, and
when a newer attempt has replaced it.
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
from ..state import StateLockBusy
from ..verified_no_changes import VERIFIED_NO_CHANGES_OUTCOME
from . import aux_branch, bootstrap, state
from .billing import subscription_env
from .driver import ClaudeCloudRoutine, CloudDriver, CloudStart
from .outcome import OUTCOME_FILENAME, PROMPT_FILENAME, parse_outcome
from .secret_env import take_variable

EXIT_OK = 0
EXIT_START_FAILED = 3
EXIT_OUTCOME_INVALID = 4
EXIT_BRANCH = 5
EXIT_TIMEOUT = 6
EXIT_WATCHER_ERROR = 7
EXIT_STOP_UNDELIVERED = 8

# The first line a starting watcher logs. The failure classifier reads a
# claude-cloud log with no such line as a watcher that never ran (a launch
# prefix that failed, an import error) and moves the role chain off the cloud
# harness, as it does for MARK_UNAVAILABLE.
WATCHER_BANNER = "CLOUD_WATCHER_START"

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

# How much of a failed start's echoed output (the fire endpoint's response body,
# or a git error) reaches the log. The end is kept: a limit or error message is
# usually last.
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


def _delete_branches(
    repo: Path, branches: Sequence[str], log: Callable[[str], None], env: Mapping[str, str]
) -> None:
    for branch in branches:
        if not aux_branch.delete_branch(repo, branch, env=env):
            log(f"cloud: could not delete branch {branch} on origin")


def _save_state(path: Path, record: state.CloudSessionState, log: Callable[[str], None]) -> bool:
    try:
        state.save(path, record)
    except (OSError, StateLockBusy) as exc:
        log(f"{MARK_WATCHER_ERROR}: could not write {path.name}: {exc}")
        return False
    return True


def _finish_state(
    path: Path, recorded: state.CloudSessionState, log: Callable[[str], None]
) -> state.CloudSessionState | None:
    """Record ``recorded`` as finished unless the file has moved on to another session.

    Returns the record the file holds afterwards (None when it holds none), or
    ``recorded`` itself, still unfinished, when the file could not be written.
    """
    try:
        settled = state.save_finished(path, recorded)
    except (OSError, StateLockBusy) as exc:
        log(f"{MARK_WATCHER_ERROR}: could not write {path.name}: {exc}")
        return recorded
    if settled is None or not settled.is_same_session(recorded):
        log(f"cloud: {path.name} no longer holds session {recorded.session_id}; left as it is")
    return settled


def _held_elsewhere(
    record: state.CloudSessionState, session_id: str | None, attempt: int | None
) -> bool:
    """Whether ``record`` is not the session and attempt named; a name left None matches any."""
    return (session_id is not None and record.session_id != session_id) or (
        attempt is not None and record.attempt != attempt
    )


def release_session(
    sessions_dir: Path,
    issue_number: int,
    repo: Path,
    driver: CloudDriver,
    *,
    env: Mapping[str, str],
    log: Callable[[str], None] = print,
    expected_session_id: str | None = None,
    expected_attempt: int | None = None,
) -> state.CloudSessionState | None:
    """Stop the issue's recorded session if it never finished, and remove its branches.

    The single place a cloud session is let go of: the watcher calls it before
    starting a new attempt, and the fleet calls it when it reaps a dead
    watcher. Returns the recorded state, or None when the issue has none. The
    state comes back finished only once the stop was delivered (or none was
    needed) and the record was saved; otherwise it stays unfinished on disk
    and the next call tries again. Safe to call any number of times.

    With ``expected_session_id`` and ``expected_attempt`` the call acts only on
    that session: a record that holds another one (a newer attempt began after
    the caller looked) is returned untouched, with nothing stopped or removed.
    The finished record is likewise saved only while the file still holds the
    session acted on, under the record's lock (see ``state.save_finished``), so
    a newer attempt's record is never overwritten; the call then returns what
    the file holds, which is None when it holds nothing any more.
    """
    path = state.state_path(sessions_dir, issue_number)
    recorded = state.load(path)
    if recorded is None or recorded.finished:
        return recorded
    if _held_elsewhere(recorded, expected_session_id, expected_attempt):
        log(
            f"cloud: {path.name} holds session {recorded.session_id} "
            f"(attempt {recorded.attempt}), not session {expected_session_id} "
            f"(attempt {expected_attempt}); nothing to release"
        )
        return recorded
    stopped = _send_stop(driver, recorded.session_id, repo, env)
    if not stopped:
        log(f"{MARK_STOP_UNDELIVERED}: session {recorded.session_id} may still be running")
    elif recorded.session_id:
        log(f"cloud: stop sent to session {recorded.session_id} (delivered=True)")
    _delete_branches(repo, (recorded.prompt_branch, recorded.outcome_branch), log, env)
    if not stopped:
        return recorded
    return _finish_state(path, recorded, log)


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
    """Drive one cloud session to an outcome. Returns the process exit code.

    ``env`` is the environment of every child process the run starts (git, the
    claude CLI); it must hold no secret.
    """
    repo = cfg.worktree
    attempt = _stop_earlier_session(cfg, driver, env, log)
    suffix = f"issue-{cfg.issue_number}-a{attempt}"
    prompt_branch = f"{bootstrap.PROMPT_BRANCH_PREFIX}{suffix}"
    outcome_branch = f"fleet-outcome/{suffix}"
    aux_branches = (prompt_branch, outcome_branch)
    path = state.state_path(cfg.sessions_dir, cfg.issue_number)

    try:
        aux_branch.push_head(repo, cfg.branch, env=env)
        start_head = aux_branch.remote_heads(repo, [cfg.branch], env=env).get(cfg.branch)
    except aux_branch.AuxBranchError as exc:
        if not exc.rejected:
            _log_unavailable(log, f"could not publish {cfg.branch}", str(exc))
            return EXIT_BRANCH
        log(f"{MARK_BRANCH_REJECTED}: could not publish {cfg.branch}: {exc}")
        return EXIT_BRANCH
    # The outcome branch is cleared because a stale one would be read as this
    # session's result. The prompt branch is published with force=True, so a
    # stale one cannot reject the push.
    if not aux_branch.delete_branch(repo, outcome_branch, env=env):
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
            env=env,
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
        _delete_branches(repo, (prompt_branch,), log, env)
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
        _delete_branches(repo, aux_branches, log, env)
        return EXIT_WATCHER_ERROR
    log(f"cloud: session {start.session_id or '(no id)'} started {start.url}")

    def finish(code: int, *, stopped: bool = True) -> int:
        _delete_branches(repo, aux_branches, log, env)
        if stopped:
            _finish_state(path, current, log)
        return code

    def mirror_branch() -> str | None:
        """Fast-forward the worktree to the work branch; None, after logging, when it cannot."""
        try:
            return aux_branch.fast_forward(repo, cfg.branch, env=env)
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
        text = aux_branch.read_file_branch(repo, outcome_branch, OUTCOME_FILENAME, env=env)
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
                if head == outcome["head_sha"]:
                    return complete(outcome, f"cloud: session completed at {head[:12]}")
                problem = (
                    f"outcome names head {outcome['head_sha'][:12]} "
                    f"but the worktree is at {head[:12]} after mirroring {cfg.branch}"
                )
            else:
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
            heads = aux_branch.remote_heads(repo, [cfg.branch, outcome_branch], env=env)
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


# Arguments that only a process starting a session requires, and only one releasing
# a session uses. Start mode requires its own and refuses the release ones. Release
# mode requires only ``repo_root`` and refuses nothing: it ignores the start ones,
# except ``fire_token_env``, which it uses to drop the token from its environment.
_START_ARGUMENTS = ("branch", "prompt_path", "trigger_id", "fire_token_env")
_RELEASE_ARGUMENTS = ("repo_root", "expect_session", "expect_attempt", "log_file")


def build_parser() -> argparse.ArgumentParser:
    """The command line of both modes; each mode's own arguments are checked by ``main``."""
    parser = argparse.ArgumentParser(prog="charlie_work.cloud_session.watch")
    parser.add_argument("--issue", type=int, required=True)
    parser.add_argument("--sessions-dir", type=Path, required=True)
    parser.add_argument(
        "--release-only",
        action="store_true",
        help="stop the issue's recorded session and remove its branches, then exit",
    )
    start = parser.add_argument_group("starting a session (required unless --release-only)")
    start.add_argument("--branch")
    start.add_argument("--prompt-path", type=Path)
    start.add_argument("--local-outcome-filename", default=".worker-outcome.json")
    start.add_argument("--poll-seconds", type=float, default=60.0)
    start.add_argument("--max-session-minutes", type=float, default=120.0)
    start.add_argument("--session-label", default="fleet")
    start.add_argument("--trigger-id")
    start.add_argument(
        "--fire-token-env",
        help="the fire token's variable; --release-only removes it from its environment",
    )
    release = parser.add_argument_group("releasing a session (--release-only)")
    release.add_argument("--repo-root", type=Path, help="checkout git and the CLI run from")
    release.add_argument(
        "--expect-session",
        help="release only this session; a record holding another one is left alone",
    )
    release.add_argument(
        "--expect-attempt",
        type=int,
        help="release only this attempt; a record holding another one is left alone",
    )
    release.add_argument("--log-file", type=Path, help="appended to; default is standard output")
    parser.add_argument("--claude-command", nargs="+", default=["claude"])
    return parser


def _flag(name: str) -> str:
    return "--" + name.replace("_", "-")


def _check_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Exit with a usage error unless ``args`` fits the mode ``--release-only`` selects."""
    required, refused = (
        (("repo_root",), ()) if args.release_only else (_START_ARGUMENTS, _RELEASE_ARGUMENTS)
    )
    missing = [_flag(name) for name in required if getattr(args, name) is None]
    if missing:
        parser.error(f"the following arguments are required: {', '.join(missing)}")
    stray = [_flag(name) for name in refused if getattr(args, name) is not None]
    if stray:
        parser.error(f"only valid with --release-only: {', '.join(stray)}")


def _file_log(path: Path) -> Callable[[str], None]:
    """A log appending timestamped lines to ``path``; a line that cannot be written is dropped."""

    def log(line: str) -> None:
        try:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"{_now_iso()} {line}\n")
        except OSError:
            pass

    return log


def _release_only(args: argparse.Namespace, log: Callable[[str], None]) -> int:
    """Release the issue's session from the repo root.

    Exits 0 for a record that is absent, finished, or holds a session or
    attempt other than ``--expect-session`` and ``--expect-attempt`` name: a
    newer attempt owns the issue's session then.
    """
    # The reap's ``_release_env`` already strips the token; this covers a release run
    # by hand and a sidecar written before ``--fire-token-env`` existed. Drop it before
    # any child process starts.
    take_variable(os.environ, args.fire_token_env or "")
    # A release starts no session, so the trigger id and token variable go unused.
    driver = ClaudeCloudRoutine("", "", tuple(args.claude_command))
    released = release_session(
        args.sessions_dir,
        args.issue,
        args.repo_root,
        driver,
        env=subscription_env(os.environ),
        log=log,
        expected_session_id=args.expect_session,
        expected_attempt=args.expect_attempt,
    )
    if released is None:
        log(f"cloud: issue {args.issue} has no recorded session")
        return EXIT_OK
    superseded = _held_elsewhere(released, args.expect_session, args.expect_attempt)
    return EXIT_OK if released.finished or superseded else EXIT_STOP_UNDELIVERED


def _watch(args: argparse.Namespace, log: Callable[[str], None]) -> int:
    # The token goes to the driver and out of this process's environment before
    # any child process starts: a launch prefix put it here for the fire alone.
    token = take_variable(os.environ, args.fire_token_env)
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
        args.trigger_id, args.fire_token_env, tuple(args.claude_command), token=token
    )
    return run(cfg, driver, env=subscription_env(os.environ), log=log)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _check_arguments(parser, args)

    def stdout_log(line: str) -> None:
        print(line, flush=True)

    log = _file_log(args.log_file) if args.log_file is not None else stdout_log
    try:
        if args.release_only:
            return _release_only(args, log)
        # The leading newline keeps the banner on a line of its own when a launch
        # prefix left the log mid-line; the classifier only accepts a whole line.
        log("\n" + WATCHER_BANNER)
        return _watch(args, log)
    except Exception as exc:
        log(f"{MARK_WATCHER_ERROR}: {type(exc).__name__}: {exc}")
        log(traceback.format_exc().rstrip())
        return EXIT_WATCHER_ERROR


if __name__ == "__main__":
    sys.exit(main())
