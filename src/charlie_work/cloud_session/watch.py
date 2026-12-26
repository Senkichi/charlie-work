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
from .outcome import OUTCOME_FILENAME, PROMPT_FILENAME, outcome_problem, parse_outcome
from .secret_env import take_variable
from .visibility import PUBLIC, VISIBILITIES, repo_visibility

EXIT_OK = 0
EXIT_START_FAILED = 3
EXIT_OUTCOME_INVALID = 4
EXIT_BRANCH = 5
EXIT_TIMEOUT = 6
EXIT_WATCHER_ERROR = 7
EXIT_STOP_UNDELIVERED = 8

WATCHER_BANNER = "CLOUD_WATCHER_START"

MARK_UNAVAILABLE = "CLOUD_UNAVAILABLE"
MARK_BRANCH_REJECTED = "CLOUD_BRANCH_REJECTED"
MARK_OUTCOME_INVALID = "CLOUD_OUTCOME_INVALID"
MARK_TIMEOUT = "CLOUD_SESSION_TIMEOUT"
MARK_WATCHER_ERROR = "CLOUD_WATCHER_ERROR"
MARK_STOP_UNDELIVERED = "CLOUD_STOP_UNDELIVERED"

_NO_PUSH_OUTCOMES = ("blocked", VERIFIED_NO_CHANGES_OUTCOME)

HEAD_SETTLE_POLLS = 2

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
    allow_public_repo: bool = False
    repo_visibility: str | None = None
    rework: bool = False


def _lookup_visibility(repo: Path, env: Mapping[str, str]) -> str | None:
    return repo_visibility(repo, env=env)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _send_stop(driver: CloudDriver, session_id: str, repo: Path, env: Mapping[str, str]) -> bool:
    if not session_id:
        return True
    try:
        return driver.send(session_id, bootstrap.STOP_TEXT, cwd=repo, env=env)
    except Exception:
        return False


def _log_unavailable(log: Callable[[str], None], reason: str, detail: str = "") -> None:
    if detail:
        log(detail[-ECHO_TAIL_CHARS:])
    log(f"{MARK_UNAVAILABLE}: {reason}")


def _delete_branches(
    repo: Path, branches: Sequence[str], log: Callable[[str], None], env: Mapping[str, str]
) -> None:
    for branch in branches:
        if not aux_branch.delete_branch(repo, branch, env=env):
            log(f"cloud: could not delete branch {branch} on origin")


def _delete_session_branches(
    repo: Path,
    prompt_branch: str,
    outcome_branch: str,
    *,
    stopped: bool,
    log: Callable[[str], None],
    env: Mapping[str, str],
) -> None:
    branches = (prompt_branch, outcome_branch) if stopped else (prompt_branch,)
    _delete_branches(repo, branches, log, env)


def _withdraw_work_branch(
    repo: Path,
    branch: str,
    pushed_head: str | None,
    log: Callable[[str], None],
    env: Mapping[str, str],
) -> None:
    try:
        tip = aux_branch.remote_heads(repo, [branch], env=env).get(branch)
    except aux_branch.AuxBranchError as exc:
        log(f"cloud: could not check {branch} on origin, left it: {exc}")
        return
    if pushed_head is None or tip != pushed_head:
        log(f"cloud: left {branch} on origin, which is not at the commit this run pushed")
        return
    _delete_branches(repo, (branch,), log, env)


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
    return (session_id is not None and record.session_id != session_id) or (
        attempt is not None and record.attempt != attempt
    )


@dataclass(frozen=True)
class _Release:
    record: state.CloudSessionState | None
    stopped: bool = True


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
    return _release(
        sessions_dir,
        issue_number,
        repo,
        driver,
        env=env,
        log=log,
        expected_session_id=expected_session_id,
        expected_attempt=expected_attempt,
    ).record


def _release(
    sessions_dir: Path,
    issue_number: int,
    repo: Path,
    driver: CloudDriver,
    *,
    env: Mapping[str, str],
    log: Callable[[str], None],
    expected_session_id: str | None,
    expected_attempt: int | None,
) -> _Release:
    path = state.state_path(sessions_dir, issue_number)
    recorded = state.load(path)
    if recorded is None or recorded.finished:
        return _Release(recorded)
    if _held_elsewhere(recorded, expected_session_id, expected_attempt):
        log(
            f"cloud: {path.name} holds session {recorded.session_id} "
            f"(attempt {recorded.attempt}), not session {expected_session_id} "
            f"(attempt {expected_attempt}); nothing to release"
        )
        return _Release(recorded)
    stopped = _send_stop(driver, recorded.session_id, repo, env)
    if not stopped:
        log(f"{MARK_STOP_UNDELIVERED}: session {recorded.session_id} may still be running")
    elif recorded.session_id:
        log(f"cloud: stop sent to session {recorded.session_id} (delivered=True)")
    _delete_session_branches(
        repo, recorded.prompt_branch, recorded.outcome_branch, stopped=stopped, log=log, env=env
    )
    if not stopped:
        return _Release(recorded, stopped=False)
    return _Release(_finish_state(path, recorded, log))


def _age_seconds(started_at: str) -> float:
    try:
        started = datetime.fromisoformat(started_at)
    except ValueError:
        return 0.0
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - started).total_seconds())


def _stop_earlier_session(
    cfg: WatchConfig, driver: CloudDriver, env: Mapping[str, str], log: Callable[[str], None]
) -> int | None:
    released = _release(
        cfg.sessions_dir,
        cfg.issue_number,
        cfg.worktree,
        driver,
        env=env,
        log=log,
        expected_session_id=None,
        expected_attempt=None,
    )
    earlier = released.record
    if earlier is None:
        return 1
    if not released.stopped:
        bound = cfg.max_session_minutes * 60 + cfg.poll_seconds
        if _age_seconds(earlier.started_at) < bound:
            _log_unavailable(
                log,
                f"session {earlier.session_id} (attempt {earlier.attempt}) may still be "
                "running: its stop was not delivered",
            )
            return None
        log(
            f"cloud: session {earlier.session_id} (attempt {earlier.attempt}, started "
            f"{earlier.started_at}) is abandoned: its stop was not delivered within "
            f"{bound / 60:g} minutes"
        )
        _delete_branches(cfg.worktree, (earlier.prompt_branch, earlier.outcome_branch), log, env)
    return earlier.attempt + 1


def _refuses_public_repo(
    cfg: WatchConfig,
    env: Mapping[str, str],
    visibility: Callable[[Path, Mapping[str, str]], str | None],
    log: Callable[[str], None],
) -> bool:
    if cfg.allow_public_repo:
        return False
    found = cfg.repo_visibility or visibility(cfg.worktree, env)
    if found not in VISIBILITIES:
        _log_unavailable(
            log,
            "could not read the repo's visibility; a public repo needs cloud.allow_public_repo",
        )
        return True
    if found == PUBLIC:
        _log_unavailable(
            log,
            "the repo is public and the worker prompt would be published on a branch of "
            "origin; set cloud.allow_public_repo to allow it",
        )
        return True
    return False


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
    visibility: Callable[[Path, Mapping[str, str]], str | None] = _lookup_visibility,
) -> int:
    repo = cfg.worktree
    attempt = _stop_earlier_session(cfg, driver, env, log)
    if attempt is None or _refuses_public_repo(cfg, env, visibility, log):
        return EXIT_START_FAILED
    suffix = f"issue-{cfg.issue_number}-a{attempt}"
    prompt_branch = f"{bootstrap.PROMPT_BRANCH_PREFIX}{suffix}"
    outcome_branch = f"fleet-outcome/{suffix}"
    path = state.state_path(cfg.sessions_dir, cfg.issue_number)

    try:
        branch_existed = cfg.branch in aux_branch.remote_heads(repo, [cfg.branch], env=env)
        aux_branch.push_head(repo, cfg.branch, env=env)
        start_head = aux_branch.remote_heads(repo, [cfg.branch], env=env).get(cfg.branch)
    except aux_branch.AuxBranchError as exc:
        if not exc.rejected:
            _log_unavailable(log, f"could not publish {cfg.branch}", str(exc))
            return EXIT_BRANCH
        log(f"{MARK_BRANCH_REJECTED}: could not publish {cfg.branch}: {exc}")
        return EXIT_BRANCH
    if not aux_branch.delete_branch(repo, outcome_branch, env=env):
        _log_unavailable(log, f"could not clear {outcome_branch} before starting")
        return EXIT_BRANCH
    try:
        aux_branch.push_file_branch(
            repo,
            prompt_branch,
            PROMPT_FILENAME,
            bootstrap.build_prompt_file(
                cfg.prompt_text,
                branch=cfg.branch,
                outcome_branch=outcome_branch,
                rework=cfg.rework,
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
        if not branch_existed:
            _withdraw_work_branch(repo, cfg.branch, start_head, log, env)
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
        _delete_session_branches(
            repo, prompt_branch, outcome_branch, stopped=stopped, log=log, env=env
        )
        return EXIT_WATCHER_ERROR
    log(f"cloud: session {start.session_id or '(no id)'} started {start.url}")

    def finish(code: int, *, stopped: bool = True) -> int:
        _delete_session_branches(
            repo, prompt_branch, outcome_branch, stopped=stopped, log=log, env=env
        )
        if stopped:
            _finish_state(path, current, log)
        return code

    def mirror_branch() -> str | None:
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
        nonlocal unsettled
        text = aux_branch.read_file_branch(repo, outcome_branch, OUTCOME_FILENAME, env=env)
        if text is None:
            problem = f"could not read {OUTCOME_FILENAME} from {outcome_branch}"
        else:
            outcome = parse_outcome(text, rework=cfg.rework)
            if outcome is None:
                why = outcome_problem(text, rework=cfg.rework)
                log(
                    f"{MARK_OUTCOME_INVALID}: {outcome_branch} holds no usable "
                    f"{OUTCOME_FILENAME}: {why}"
                )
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


_START_ARGUMENTS = ("branch", "prompt_path", "trigger_id", "fire_token_env")
_RELEASE_ARGUMENTS = ("repo_root", "expect_session", "expect_attempt", "log_file")


def build_parser() -> argparse.ArgumentParser:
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
    start.add_argument("--allow-public-repo", action="store_true")
    start.add_argument("--rework", action="store_true", help="the branch has a pull request")
    start.add_argument(
        "--repo-visibility",
        choices=VISIBILITIES,
        help="the repo's visibility as the launcher read it; looked up here when absent",
    )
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
    def log(line: str) -> None:
        try:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(f"{_now_iso()} {line}\n")
        except OSError:
            pass

    return log


def _release_only(args: argparse.Namespace, log: Callable[[str], None]) -> int:
    take_variable(os.environ, args.fire_token_env or "")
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
        allow_public_repo=args.allow_public_repo,
        repo_visibility=args.repo_visibility,
        rework=args.rework,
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
        log("\n" + WATCHER_BANNER)
        return _watch(args, log)
    except Exception as exc:
        log(f"{MARK_WATCHER_ERROR}: {type(exc).__name__}: {exc}")
        log(traceback.format_exc().rstrip())
        return EXIT_WATCHER_ERROR


if __name__ == "__main__":
    sys.exit(main())
