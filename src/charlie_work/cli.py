from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from . import CLI_NAME
from .closing_keyword_gate_command import (
    register_closing_keyword_check_subparser,
    run_closing_keyword_check_command,
)
from .mojibake_gate import find_mojibake_in_diff
from .wait_pr import register_wait_pr_subparser, run_wait_pr_command
from .ast_equivalence_gate_command import (
    register_ast_equivalence_check_subparser,
    run_ast_equivalence_check_command,
)
from .collect_only_gate_command import (
    register_collect_only_check_subparser,
    run_collect_only_check_command,
)
from .private_slug_check_command import (
    register_private_slug_check_subparser,
    run_private_slug_check_command,
)
from .junit_recorded_gate_command import (
    register_junit_recorded_check_subparser,
    run_junit_recorded_check_command,
)
from .experiment_report_command import (
    register_experiment_report_subparser,
    run_experiment_report_command,
)
from .issue_contract_lint_command import (
    register_lint_issue_subparser,
    run_lint_issue_command,
)
from .runners_pool_command import (
    register_runners_pool_subparsers,
    register_runners_status_subparser,
    render_runners_pool_result,
    run_runners_autoscale,
    run_runners_ensure_started,
    run_runners_scale_down,
    run_runners_status,
)
from .runners_provision_allocate_command import (
    register_runners_provision_allocate_subparsers,
    run_runners_allocate,
    run_runners_provision,
)
from .runners_shadow_status_command import (
    register_runners_shadow_status_subparser,
    render_runners_shadow_status,
    run_runners_shadow_status,
)
from .config import ConfigError, OrchestratorConfig, find_config_path
from .doctor import DoctorCheck, run_doctor
from .fleet_dispatch import (
    fleet_loop,
    run_fleet_supervise,
    run_fleet_supervise_loop,
)
from .supervise_loop import (
    DEFAULT_MAX_RELAUNCHES,
    EXIT_FLEET_PAUSED,
    EXIT_RESTART_REQUESTED,
    PREFLIGHT_REFUSAL_EXIT_CODE,
)
from .fleet_pause import (
    ignore_pause_requested,
    mark_pass_running,
    refuse_pass_while_paused,
    register_fleet_pause_subparsers,
    run_fleet_pause,
    run_fleet_resume,
)
from .control_plane_priority import raise_supervisor_to_normal
from .dashboard_command import (
    DASHBOARD_COMMAND,
    register_dashboard_subparsers,
    run_dashboard_command,
)
from .gang_command import GANG_COMMAND, register_gang_subparsers, run_gang_command
from .scheme_command import (
    SCHEME_COMMAND,
    register_scheme_subparsers,
    run_scheme_command,
)
from .fleet_queue_render import render_fleet_queue
from .fleet_registry import Unresolved, read_fleet_registry, touch_repo
from .fleet_status import (  # noqa: F401  (deliberate re-export)
    FLEET_STATUS_REPO_TIMEOUT_SECONDS,
    run_fleet_status,
)
from .fleet_retire import run_fleet_retire, run_fleet_unretire
from .fleet_stop import register_fleet_stop_subparser, run_fleet_stop
from .global_config import load_fleet_global_config, load_layered_config
from .github import (
    GitHub,
    GitHubError,
    GitHubLike,
)
from .local_issues import github_client_for
from . import layout
from .dirty_tree import check_working_tree_clean
from .logging_setup import configure_logging
from .notify import AttentionDigest, AttentionEntry, emit_digest
from .notify_freshness import resolve_fleet_notify
from .paths import RepoNotFoundError, RuntimePaths, find_repo_root, resolved_layout, runtime_paths
from .quiesce import check_quiescence
from .state import StateLockBusy, load_state_locked, utc_now
from .subprocess_runner import run_captured
from .state_migration import apply_state_dir_migration, gather_migration_inputs
from .supervise import (
    DEFAULT_SYNC_STARVATION_SECONDS,
    orchestrator_root,
    self_deploy,
    supervisor_runtime_paths,
)

from .worktree import clean_worktrees, merge_clean_results
from .command_result import CommandResult
from .workflow import OrchestratorApp


def _add_dry_run(parser: argparse.ArgumentParser, *, help: str | None = None) -> None:
    parser.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS, help=help)


def _add_no_cache_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--no-cache",
        action="store_true",
        default=False,
        help="Bypass the status-snapshot cache (#1463); compute live status.",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=CLI_NAME)
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--repo", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true", dest="json_output")
    parser.add_argument("--verbose", action="store_true", help="Enable debug-level logging")
    parser.add_argument(
        "--fleet-dir", type=str, default=None, help="Override fleet directory path"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    roll_call = subparsers.add_parser("roll-call")
    _add_no_cache_arg(roll_call)
    doctor = subparsers.add_parser("doctor")
    doctor.add_argument(
        "--adapter-probe",
        action="store_true",
        dest="adapter_probe",
        help=(
            "Also execute the configured worker adapter's CLI probe (e.g. "
            "'devin --version') and surface stale/failed launched sessions. "
            "Off by default because probes run external binaries."
        ),
    )
    doctor.add_argument(
        "--live",
        action="store_true",
        dest="live",
        help=(
            "Validate gh --json field lists against the live gh CLI by executing "
            "read-only queries. Off by default because it requires network access "
            "to GitHub."
        ),
    )
    register_dashboard_subparsers(subparsers)
    register_gang_subparsers(subparsers)
    register_scheme_subparsers(subparsers)
    subparsers.add_parser("bootstrap-labels")
    subparsers.add_parser("intake")

    claim = subparsers.add_parser("claim")
    claim.add_argument("issue", type=int, help="Issue number to claim or release")
    claim.add_argument(
        "--release",
        action="store_true",
        help="Release an existing operator claim instead of recording one",
    )

    reconcile = subparsers.add_parser("mop-up")
    reconcile.add_argument(
        "--fix",
        action="store_true",
        help=(
            "Apply label/state repairs for detected drift, after running the "
            "dead-worker sweep. Without this flag reconcile repairs nothing "
            "and never signals or reaps a Worker."
        ),
    )

    subparsers.add_parser("review-queue")
    subparsers.add_parser("operator-queue")

    reap_reviews = subparsers.add_parser(
        "reap-reviews",
        help=(
            "Force-reap dead review claims without waiting for a loop pass "
            "(issue #1874). Runs the same stalled/verdict/orphan sweeps "
            "dispatch_reviews runs at the top of every pass. When the repo's "
            "supervisor lock is free it also runs dispatch_reviews under the "
            "lock so freed claims re-dispatch immediately; when the lock is "
            "held (a live or wedged supervisor owns the lane) it reaps "
            "anyway — the sweeps never launch a reviewer — and freed claims "
            "re-dispatch on the next pass."
        ),
    )
    reap_reviews.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Cap reviewer launches on the dispatch phase (lock-free mode only).",
    )
    _add_dry_run(reap_reviews)

    dispatch = subparsers.add_parser("work")
    mark_pass_running(dispatch)
    dispatch.add_argument("--limit", type=int, default=None)
    dispatch.add_argument(
        "--issues",
        type=str,
        default=None,
        help=(
            "Comma-separated issue numbers to dispatch explicitly, e.g. "
            "'565,570,572'. Overrides the newest-first heuristic so the operator "
            "can dispatch dependency-ordered waves (foundations before leaves). "
            "Numbers that are not currently dispatchable are skipped."
        ),
    )

    review = subparsers.add_parser(
        "why-charlie-hate",
        help=(
            "(Re)generate a PR's review packet. Despite the name this is a "
            "mutating command, not a read-only diagnostic: it rewrites "
            "prs/pr-N/review-decision.json (voiding a stale-head verdict "
            "back to a pending stub), resets the PR's review state entry to "
            "'reviewing', and fires the review_started label transition. A "
            "recorded verdict that is still valid -- pinned to the live "
            "head, or carrying forward to it -- is refused unless "
            "--force-rereview is given (issue #1695)."
        ),
        description=(
            "(Re)generate the review packet for a PR and reset its review "
            "state. Despite the name this is a mutating command, not a "
            "read-only diagnostic: it rewrites "
            "prs/pr-N/review-decision.json (voiding a stale-head verdict "
            "back to a pending stub), resets the PR's review state entry to "
            "'reviewing', and fires the review_started label transition. A "
            "recorded verdict that is still valid -- pinned to the live "
            "head, or carrying forward to it -- is refused unless "
            "--force-rereview is given (issue #1695)."
        ),
    )
    review.add_argument("--pr", type=int, required=True)
    review.add_argument(
        "--force-rereview",
        action="store_true",
        help=(
            "Discard a still-valid recorded verdict and regenerate the "
            "packet anyway; the voided verdict is preserved in the rounds "
            "archive before the pending stub overwrites it."
        ),
    )

    record = subparsers.add_parser("verdict")
    record.add_argument("--pr", type=int, required=True)
    record.add_argument(
        "--decision", choices=["approved", "request_changes", "blocked"], required=True
    )
    record.add_argument("--summary", default="")
    record.add_argument("--summary-file", type=Path, default=None)
    record.add_argument("--reviewed-head", default=None)
    record.add_argument("--comment", action="store_true")

    unescalate = subparsers.add_parser("unescalate")
    unescalate.add_argument("--pr", type=int, default=None)
    unescalate.add_argument("--issue", type=int, default=None)
    unescalate.add_argument(
        "--requeue",
        action="store_true",
        help=(
            "Drop the issue back to the never-dispatched baseline even on a "
            "no-remote repo whose finished worker branch would otherwise be "
            "parked for the local path (agent:review-ready). Only affects "
            "the no-live-PR issue path -- it changes nothing for an "
            "unescalated open PR. Use when a fresh worker should start over "
            "instead of reviewing the parked work (issue #1970)."
        ),
    )
    _add_dry_run(unescalate)

    merge_check = subparsers.add_parser(
        "merge-check",
        help=(
            "Preflight: exit 0 only if PR is approved at its current head "
            "(issue #894). Read-only — never merges. Intended for a PreToolUse "
            "hook to gate a raw `gh pr merge`, which otherwise bypasses every "
            "authorization check in this codebase."
        ),
    )
    merge_check.add_argument("pr", type=int, help="PR number to check")

    merge_authorize = subparsers.add_parser(
        "merge-authorize",
        help=(
            "Record an operator's explicit authorization to merge a worker PR "
            "(issue #934). Writes an authorized_override into the PR's "
            "review-decision.json, bound to the current head SHA, so the "
            "tripwire and merge-check read a recorded authorization rather "
            "than inferring one. Requires --reason; never weakens the control."
        ),
    )
    merge_authorize.add_argument("pr", type=int, help="PR number to authorize")
    merge_authorize.add_argument(
        "--reason",
        default=None,
        help=(
            "Why this merge is authorized (e.g. 'CI green, stale decision "
            "overridden after content review'). Mandatory — a tripwire that "
            "can be silenced silently is no control, before the merge as "
            "much as after it."
        ),
    )
    merge_authorize.add_argument(
        "--by",
        default=None,
        help="Operator who authorized the merge (recorded for audit).",
    )
    merge_authorize.add_argument(
        "--sha",
        default=None,
        help=(
            "SHA to bind the authorization to. Defaults to the PR's live "
            "headRefOid. An authorization that does not name the SHA it "
            "authorizes reintroduces the rebase-moved-head hole (#802/#804)."
        ),
    )

    merge_ready = subparsers.add_parser("ship-it")
    merge_ready.add_argument("--pr", type=int, required=True)
    merge_group = merge_ready.add_mutually_exclusive_group()
    merge_group.add_argument("--merge", action="store_true", dest="merge")
    merge_group.add_argument("--no-merge", action="store_false", dest="merge")
    merge_ready.set_defaults(merge=None)

    loop = subparsers.add_parser("bash-rats")
    mark_pass_running(loop)
    loop.add_argument("--limit", type=int, default=None)
    loop.add_argument(
        "--once",
        action="store_true",
        default=False,
        help="Run a single pass and exit (preserves legacy behavior).",
    )
    loop.add_argument(
        "--poll-interval",
        type=int,
        default=None,
        dest="poll_interval",
        help="Override supervisor poll_interval_seconds from config.",
    )
    loop.add_argument(
        "--max-runtime",
        type=int,
        default=None,
        dest="max_runtime",
        help="Override supervisor max_runtime_minutes from config (0 = unlimited).",
    )
    loop_merge_group = loop.add_mutually_exclusive_group()
    loop_merge_group.add_argument("--merge", action="store_true", dest="merge")
    loop_merge_group.add_argument("--no-merge", action="store_false", dest="merge")
    loop.set_defaults(merge=None)

    fleet = subparsers.add_parser("fleet")
    fleet_sub = fleet.add_subparsers(dest="fleet_command", required=True)
    fleet_status_parser = fleet_sub.add_parser("status")
    _add_no_cache_arg(fleet_status_parser)
    fleet_retire_parser = fleet_sub.add_parser(
        "retire",
        help=(
            "Set fleet.retired: true in this repo's own orchestrator.config.yaml "
            "(issue #2754). The registry entry is kept; the repo winds down on "
            "the next pass and is then skipped."
        ),
    )
    _add_dry_run(fleet_retire_parser)
    fleet_unretire_parser = fleet_sub.add_parser(
        "unretire",
        help="Set fleet.retired: false in this repo's own orchestrator.config.yaml.",
    )
    _add_dry_run(fleet_unretire_parser)
    fleet_sub.add_parser("review-queue")
    fleet_sub.add_parser("operator-queue")

    fleet_work = fleet_sub.add_parser("work")
    mark_pass_running(fleet_work)
    fleet_work.add_argument("--limit", type=int, default=None)
    fleet_work.add_argument(
        "--repos",
        type=str,
        default=None,
        help=(
            "Comma-separated repo keys to process explicitly, e.g. "
            "'owner/repo1,owner/repo2'. Overrides the oldest-last_seen heuristic."
        ),
    )

    fleet_bash_rats = fleet_sub.add_parser("bash-rats")
    mark_pass_running(fleet_bash_rats)
    fleet_bash_rats.add_argument("--limit", type=int, default=None)
    fleet_bash_rats.add_argument(
        "--repos",
        type=str,
        default=None,
        help=(
            "Comma-separated repo keys to process explicitly, e.g. "
            "'owner/repo1,owner/repo2'. Overrides the oldest-last_seen heuristic."
        ),
    )
    fleet_bash_rats_merge_group = fleet_bash_rats.add_mutually_exclusive_group()
    fleet_bash_rats_merge_group.add_argument("--merge", action="store_true", dest="merge")
    fleet_bash_rats_merge_group.add_argument("--no-merge", action="store_false", dest="merge")
    fleet_bash_rats.set_defaults(merge=None)

    fleet_supervise = fleet_sub.add_parser("supervise")
    fleet_supervise.add_argument("--limit", type=int, default=None)
    fleet_supervise.add_argument(
        "--repos",
        type=str,
        default=None,
        help=(
            "Comma-separated repo keys to process explicitly, e.g. "
            "'owner/repo1,owner/repo2'. Overrides the oldest-last_seen heuristic."
        ),
    )
    fleet_supervise.add_argument(
        "--poll-interval",
        type=int,
        default=None,
        dest="poll_interval",
        help="Override supervisor poll_interval_seconds from config.",
    )
    fleet_supervise.add_argument(
        "--max-runtime",
        type=int,
        default=None,
        dest="max_runtime",
        help="Override supervisor max_runtime_minutes from config (0 = unlimited).",
    )
    fleet_supervise_merge_group = fleet_supervise.add_mutually_exclusive_group()
    fleet_supervise_merge_group.add_argument("--merge", action="store_true", dest="merge")
    fleet_supervise_merge_group.add_argument("--no-merge", action="store_false", dest="merge")
    fleet_supervise.set_defaults(merge=None)

    fleet_supervise_loop = fleet_sub.add_parser(
        "supervise-loop",
        help=(
            "Run `fleet supervise`, relaunching immediately when it exits to pick up "
            "new code, bounded by --max-relaunches (#862)."
        ),
    )
    fleet_supervise_loop.add_argument(
        "--max-relaunches",
        type=int,
        default=DEFAULT_MAX_RELAUNCHES,
        dest="max_relaunches",
        help=(
            "Maximum immediate relaunches before exiting and letting the scheduled "
            f"task's next tick take over (default {DEFAULT_MAX_RELAUNCHES})."
        ),
    )
    fleet_supervise_loop.add_argument(
        "supervise_args",
        nargs="*",
        help=(
            "Arguments forwarded verbatim to `fleet supervise`, e.g. "
            "`supervise-loop -- --max-runtime 0`. Passthrough rather than "
            "re-declared here so a new supervise flag needs no change in this "
            "wrapper."
        ),
    )

    register_fleet_stop_subparser(fleet_sub)
    register_fleet_pause_subparsers(fleet_sub)

    runners = subparsers.add_parser("runners")
    runners_sub = runners.add_subparsers(dest="runners_command", required=True)
    register_runners_status_subparser(runners_sub)
    register_runners_shadow_status_subparser(runners_sub)
    register_runners_pool_subparsers(runners_sub)
    register_runners_provision_allocate_subparsers(runners_sub)

    worktree_clean_parser = subparsers.add_parser("worktree-clean")
    _add_dry_run(worktree_clean_parser)

    register_closing_keyword_check_subparser(subparsers)

    mojibake_check = subparsers.add_parser(
        "mojibake-check",
        help=(
            "CI gate (issue #1057): fail if the diff introduces mojibake -- "
            "non-ASCII characters corrupted by a UTF-8/cp1252 round trip "
            "(e.g. em-dashes turned into the a-circumflex/euro/quote sequence). "
            "Scans added lines in the diff against --base (default: origin/main) "
            "using a round-trip detection derived from the encoding process, "
            "not a hardcoded list of bad sequences."
        ),
    )
    mojibake_check.add_argument(
        "--base",
        default="origin/main",
        help="Git ref to diff against (default: origin/main). Uses the "
        "two-dot diff (base..HEAD) which compares trees directly and works "
        "in shallow clones (CI uses fetch-depth: 1) where three-dot "
        "(base...HEAD) cannot resolve the merge-base.",
    )

    register_private_slug_check_subparser(subparsers)
    register_ast_equivalence_check_subparser(subparsers)
    register_collect_only_check_subparser(subparsers)
    register_junit_recorded_check_subparser(subparsers)
    register_experiment_report_subparser(subparsers)
    register_wait_pr_subparser(subparsers)
    register_lint_issue_subparser(subparsers)

    migrate_parser = subparsers.add_parser(
        "migrate-state-dir",
        help="Plan (and optionally apply) a move of a legacy state dir to its new root",
    )
    migrate_parser.add_argument(
        "--src",
        default=None,
        help="Legacy state dir to move from (default: this repo's configured runtime.state_dir)",
    )
    migrate_parser.add_argument(
        "--dst",
        default=None,
        help="New state dir to move into (default: the package's default state root)",
    )
    migrate_parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually move. Without this the command only plans and prints.",
    )
    migrate_parser.add_argument(
        "--quiesce-pattern",
        action="append",
        dest="quiesce_patterns",
        default=None,
        metavar="REGEX",
        help=(
            "Regex matched against live process command lines to prove the fleet is "
            "stopped before --apply acts; repeatable. With --apply and no pattern given, "
            "quiescence cannot be established and the move is refused. Without --apply, "
            "patterns (if given) are only reported informationally."
        ),
    )
    migrate_parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help=(
            "Override the pre-flight clean-tree gate (issue #729): --apply refuses to "
            "run when the tracked working tree differs from HEAD, since the command "
            "executes the working tree while CI only reviewed the committed tree. Pass "
            "this flag only for deliberate local testing on a dirty tree."
        ),
    )
    _add_dry_run(migrate_parser)

    tripwire = subparsers.add_parser(
        "tripwire",
        help="Manage the #502 post-merge unauthorized-merge tripwire",
    )
    tripwire_sub = tripwire.add_subparsers(dest="tripwire_command", required=True)
    tripwire_sub.add_parser(
        "status",
        help=(
            "Show pending unauthorized-merge findings (detected and not yet "
            "acknowledged) with the PR, branch and decision that pinned "
            "ok=False (issue #933). Reads state.json only — no gh calls, and "
            "it never arms the baseline as a side effect."
        ),
    )
    tripwire_ack = tripwire_sub.add_parser(
        "ack",
        help=(
            "Acknowledge a post-arming unauthorized-merge finding so it stops "
            "pinning ok=False on every pass (issue #673). Requires an explicit "
            "--reason; the tripwire never auto-acknowledges."
        ),
    )
    tripwire_ack.add_argument("pr", type=int, help="PR number to acknowledge")
    tripwire_ack.add_argument(
        "--reason",
        default=None,
        help=(
            "Why this finding is triaged (e.g. 'root cause fixed in #N', "
            "'confirmed benign per #634 audit'). Mandatory — a tripwire that "
            "can be silenced silently is no control. Validated by the handler "
            "so a missing reason exits 1 (a command failure) rather than 2 "
            "(an argparse usage error), matching every other command."
        ),
    )
    tripwire_ack.add_argument(
        "--by",
        default=None,
        help="Operator who acknowledged the finding (recorded for audit).",
    )

    return parser


def _assert_config_repo_matches(config_arg: Path | None, repo_root: Path) -> None:
    if config_arg is None:
        return
    config_dir = config_arg.expanduser().resolve().parent
    if not config_dir.exists():
        return
    config_repo = find_repo_root(config_dir, explicit=False)
    if config_repo == repo_root or not (config_repo / ".git").exists():
        return
    raise ConfigError(
        f"--config points into {config_repo}, but state resolves against {repo_root}. "
        f"--config does not select the state directory. "
        f"Pass --repo {config_repo} to operate on that repo."
    )


_STATE_AFFECTING_COMMANDS = frozenset({"verdict", "merge-authorize", "unescalate", "reap-reviews"})


def _assert_not_sibling_clone(ctx: CommandContext, args: argparse.Namespace) -> None:
    try:
        owner, name = ctx.gh._repo_owner_name()
    except GitHubError:
        return
    name_with_owner = f"{owner}/{name}"

    repo = read_fleet_registry(args.fleet_dir).get(name_with_owner)
    if repo is None or repo.repo_root is None:
        return

    registered_root = repo.repo_root
    if not registered_root.exists():
        return

    try:
        normalized_registered = find_repo_root(registered_root, explicit=True)
    except RepoNotFoundError:
        return

    if ctx.repo_root == normalized_registered:
        return

    cwd = Path.cwd()
    raise ConfigError(
        f"cwd {cwd} resolves to repo root {ctx.repo_root}, whose state root "
        f"is {ctx.paths.root}. The fleet registry has {name_with_owner} "
        f"registered at {normalized_registered} — the canonical root. "
        f"State would silently land in the sibling clone's tree, invisible "
        f"to the canonical repo. "
        f"Pass --repo {normalized_registered} to operate on the canonical repo, "
        f"or cd to {normalized_registered}."
    )


@dataclass(frozen=True)
class CommandContext:
    repo_root: Path
    config: OrchestratorConfig
    paths: RuntimePaths
    gh: GitHubLike


def bootstrap_command(
    args: argparse.Namespace,
    *,
    redirect_to_main_worktree: bool = True,
) -> CommandContext:
    repo_root = find_repo_root(
        args.repo,
        explicit=args.repo is not None,
        redirect_to_main_worktree=redirect_to_main_worktree,
    )
    _assert_config_repo_matches(args.config, repo_root)
    config = load_layered_config(repo_root, args.config, fleet_dir_override=args.fleet_dir)
    paths = runtime_paths(repo_root, config.runtime.state_dir)
    gh = github_client_for(repo_root, config, github=GitHub, dry_run=args.dry_run)
    return CommandContext(repo_root=repo_root, config=config, paths=paths, gh=gh)


def build_app(args: argparse.Namespace) -> OrchestratorApp:
    ctx = bootstrap_command(args)
    if args.repo is None and getattr(args, "command", None) in _STATE_AFFECTING_COMMANDS:
        _assert_not_sibling_clone(ctx, args)
    touch_repo(args.fleet_dir, ctx.repo_root, ctx.paths, ctx.gh, dry_run=args.dry_run)
    return OrchestratorApp(
        ctx.repo_root,
        ctx.paths,
        ctx.config,
        ctx.gh,
        dry_run=args.dry_run,
        fleet_dir_override=args.fleet_dir,
        ignore_pause=ignore_pause_requested(args),
    )


def run_doctor_command(args: argparse.Namespace) -> CommandResult:
    try:
        ctx = bootstrap_command(args)
    except ConfigError as exc:
        repo_root = find_repo_root(args.repo, explicit=args.repo is not None)
        config_path = find_config_path(repo_root, args.config)
        check = DoctorCheck(
            name="config file",
            ok=False,
            detail=f"{config_path or 'orchestrator.config.yaml'}: {exc}",
        )
        return CommandResult(
            False,
            "doctor: 1 finding(s), at least one blocking",
            {"checks": [check.to_dict()]},
        )
    config_path = find_config_path(ctx.repo_root, args.config)
    touch_repo(args.fleet_dir, ctx.repo_root, ctx.paths, ctx.gh, dry_run=args.dry_run)
    ok, checks = run_doctor(
        ctx.repo_root,
        ctx.paths,
        ctx.config,
        config_path,
        ctx.gh,
        adapter_probe=args.adapter_probe,
        live=args.live,
        fleet_dir_override=args.fleet_dir,
    )
    failed = [check for check in checks if not check.ok]
    message = (
        "doctor: all checks passed"
        if ok and not failed
        else f"doctor: {len(failed)} finding(s)"
        if ok
        else f"doctor: {len(failed)} finding(s), at least one blocking"
    )
    return CommandResult(ok, message, {"checks": [check.to_dict() for check in checks]})


def run_worktree_clean_command(args: argparse.Namespace) -> CommandResult:
    ctx = bootstrap_command(args)
    state = load_state_locked(ctx.paths.state_file)
    result = merge_clean_results(
        [
            (
                root,
                clean_worktrees(
                    ctx.repo_root, root, state, ctx.config, ctx.gh, dry_run=args.dry_run
                ),
            )
            for root in resolved_layout(ctx.config, ctx.repo_root).sweep_roots()
        ]
    )
    return CommandResult(result.ok, result.message, result.data)


def run_mojibake_check_command(args: argparse.Namespace) -> CommandResult:
    ctx = bootstrap_command(args)

    base = getattr(args, "base", "origin/main")
    result = run_captured(
        ["git", "diff", f"{base}..HEAD"],
        cwd=ctx.repo_root,
        timeout_seconds=60,
    )
    if not result.ok:
        return CommandResult(
            False,
            f"mojibake-check: could not run git diff against {base}: "
            f"{result.error or result.stderr or 'git diff failed'}",
            {"base": base},
        )

    findings = find_mojibake_in_diff(result.stdout)

    data = {
        "base": base,
        "findings": [
            {
                "path": f.path,
                "line": f.line_number,
                "content": f.content,
                "recovered": f.recovered,
            }
            for f in findings
        ],
    }

    if findings:
        lines = [f"  {f.path}:{f.line_number}: {f.content!r} -> {f.recovered!r}" for f in findings]
        message = (
            f"mojibake-check: {len(findings)} corrupted line(s) in diff "
            f"against {base}\n"
            + "\n".join(lines)
            + "\nNon-ASCII characters were corrupted by a UTF-8/cp1252 round "
            "trip. Restore the original characters -- do NOT replace them with "
            "ASCII equivalents."
        )
        return CommandResult(False, message, data)

    return CommandResult(
        True,
        f"mojibake-check: clean (diff against {base})",
        data,
    )


def _resolve_migration_root(raw: str, repo_root: Path) -> Path:
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = repo_root / candidate
    return candidate


def _migration_path_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _render_migration_plan(plan) -> str:
    lines = [
        f"src: {plan.src_root}",
        f"dst: {plan.dst_root}",
        f"children: {len(plan.children)}  movable: {len(plan.movable)}  "
        f"blocked: {len(plan.blocked)}",
    ]
    for child in plan.blocked:
        lines.append(f"  BLOCKED {child.name}")
        for reason in child.reasons:
            lines.append(f"      reason: {reason}")
        for step in child.remediation:
            lines.append(f"      remediate: {step}")
    return "\n".join(lines)


def run_migrate_state_dir_command(
    args: argparse.Namespace,
    *,
    planner=gather_migration_inputs,
    actuator=apply_state_dir_migration,
    quiescence_checker=check_quiescence,
    dirty_tree_checker=check_working_tree_clean,
) -> CommandResult:
    ctx = bootstrap_command(args)

    src_root = (
        _resolve_migration_root(args.src, ctx.repo_root)
        if args.src is not None
        else ctx.paths.root
    )
    dst_root = (
        _resolve_migration_root(args.dst, ctx.repo_root)
        if args.dst is not None
        else layout.default_state_root(ctx.repo_root).resolve()
    )

    if _migration_path_key(src_root) == _migration_path_key(dst_root):
        return CommandResult(
            True,
            f"already migrated: src and dst both resolve to {dst_root}",
            {
                "src_root": str(src_root),
                "dst_root": str(dst_root),
                "already_migrated": True,
                "applied": False,
            },
        )

    patterns = tuple(args.quiesce_patterns) if args.quiesce_patterns else ()

    plan = planner(repo_root=ctx.repo_root, src_root=src_root, dst_root=dst_root)
    rendered = _render_migration_plan(plan)
    data = {
        "src_root": str(plan.src_root),
        "dst_root": str(plan.dst_root),
        "children": len(plan.children),
        "movable": len(plan.movable),
        "blocked": [child.name for child in plan.blocked],
        "applied": False,
    }

    if not plan.ok:
        return CommandResult(False, f"{rendered}\nplan failed: {plan.error}", data)

    acting = args.apply and not args.dry_run

    if not acting:
        if args.apply and args.dry_run:
            note = "(dry-run: --apply ignored, nothing moved)"
        else:
            note = "(plan only; pass --apply to move)"
        if patterns:
            report = quiescence_checker(patterns=patterns)
            note = f"{note}\nquiesce (informational, not enforced for a dry run): {report.summary}"
        else:
            note = f"{note}\nquiesce: not checked (no --quiesce-pattern given)"
        return CommandResult(True, f"{rendered}\n{note}", data)

    if not patterns:
        return CommandResult(
            False,
            f"{rendered}\nrefusing to apply: no --quiesce-pattern given, "
            "quiescence cannot be established",
            data,
        )

    report = quiescence_checker(patterns=patterns)
    if not report.ok:
        return CommandResult(
            False,
            f"{rendered}\nrefusing to apply: fleet is not quiescent\n{report.summary}",
            data,
        )

    if not args.allow_dirty:
        dirty = dirty_tree_checker(repo_root=ctx.repo_root)
        if not dirty.ok:
            return CommandResult(
                False,
                f"{rendered}\nrefusing to apply: {dirty.error}",
                data,
            )
        if not dirty.clean:
            paths = "\n".join(f"  {p}" for p in dirty.dirty_paths)
            return CommandResult(
                False,
                f"{rendered}\nrefusing to apply: tracked working tree differs from "
                f"HEAD ({len(dirty.dirty_paths)} path(s)); the command executes the "
                f"working tree but CI only reviewed the committed tree:\n{paths}\n"
                "pass --allow-dirty to override for deliberate local testing",
                data,
            )

    outcome = actuator(plan)
    data = {
        **data,
        "applied": outcome.ok,
        "moved": list(outcome.moved),
        "rewritten_paths": outcome.rewritten_paths,
    }
    if not outcome.ok:
        data = {**data, "aborted_at": outcome.aborted_at}
        return CommandResult(
            False,
            f"{rendered}\nmigration failed after {len(outcome.moved)} moved: {outcome.error}",
            data,
        )
    return CommandResult(
        True,
        f"{rendered}\nmoved {len(outcome.moved)} children, "
        f"rewrote {outcome.rewritten_paths} embedded paths",
        data,
    )


def run_fleet_work(args: argparse.Namespace) -> CommandResult:
    repos = tuple(args.repos.split(",")) if args.repos else None

    global_config = load_fleet_global_config(
        load_layered_config,
        Path.cwd(),
        fleet_dir_override=args.fleet_dir,
        fallback=None,
        report=lambda exc: print(
            f"config load failed, fleet running without global config: {exc}", flush=True
        ),
    )

    return fleet_loop(
        fleet_dir_override=args.fleet_dir,
        global_config=global_config,
        repos=repos,
        limit=args.limit,
        merge=None,
        dry_run=args.dry_run,
        work_only=True,
        ignore_pause=ignore_pause_requested(args),
    )


def run_fleet_bash_rats(args: argparse.Namespace) -> CommandResult:
    repos = tuple(args.repos.split(",")) if args.repos else None

    global_config = load_fleet_global_config(
        load_layered_config,
        Path.cwd(),
        fleet_dir_override=args.fleet_dir,
        fallback=None,
        report=lambda exc: print(
            f"config load failed, fleet running without global config: {exc}", flush=True
        ),
    )

    state_dir = (
        global_config.runtime.state_dir if global_config is not None else layout.DEFAULT_STATE_DIR
    )
    state_root = supervisor_runtime_paths(state_dir).root
    notify_config = resolve_fleet_notify(
        getattr(global_config, "notify", None) if global_config else None,
        state_root,
    )
    deploy = self_deploy(
        orchestrator_root(),
        state_root=state_root,
        fleet_dir_override=args.fleet_dir,
        dry_run=args.dry_run,
        pull_ci_fleet=(
            global_config.fleet_supervisor.self_deploy_pull_ci_fleet
            if global_config is not None
            else False
        ),
        starvation_seconds=(
            global_config.fleet_supervisor.dependency_sync_starvation_seconds
            if global_config is not None
            else DEFAULT_SYNC_STARVATION_SECONDS
        ),
    )
    if not deploy.ok:
        print(f"self-deploy skipped: {deploy.error}", flush=True)
        if (
            deploy.alertable
            and notify_config is not None
            and getattr(notify_config, "enabled", False)
        ):
            attention_digest = AttentionDigest(
                generated_at=utc_now(),
                repo="fleet",
                transitions=(
                    AttentionEntry(
                        issue_number=-1,
                        adapter_kind="self-deploy",
                        health="ERROR",
                        previous_health=None,
                        last_log_line=deploy.error,
                        pid=None,
                    ),
                ),
            )
            emit_digest(notify_config, attention_digest)
    elif deploy.previewed:
        print(f"self-deploy: {deploy.message}", flush=True)
    elif deploy.synced:
        print(f"self-deploy: {deploy.message}", flush=True)
    elif deploy.venv_repaired:
        print(f"self-deploy: {deploy.message}", flush=True)
        if notify_config is not None and getattr(notify_config, "enabled", False):
            attention_digest = AttentionDigest(
                generated_at=utc_now(),
                repo="fleet",
                transitions=(
                    AttentionEntry(
                        issue_number=-1,
                        adapter_kind="self-deploy",
                        health="REPAIRED",
                        previous_health=None,
                        last_log_line=deploy.message,
                        pid=None,
                    ),
                ),
            )
            emit_digest(notify_config, attention_digest)
    elif deploy.starved:
        print(
            f"self-deploy: {deploy.message} -- starvation bound reached; "
            "dispatch suppressed this pass",
            flush=True,
        )

    return fleet_loop(
        fleet_dir_override=args.fleet_dir,
        global_config=global_config,
        repos=repos,
        limit=args.limit,
        merge=args.merge,
        dry_run=args.dry_run,
        work_only=False,
        drain=deploy.starved,
        ignore_pause=ignore_pause_requested(args),
    )


def run_fleet_supervise_command(args: argparse.Namespace) -> CommandResult:
    repos = tuple(args.repos.split(",")) if args.repos else None

    return run_fleet_supervise(
        fleet_dir_override=args.fleet_dir,
        repos=repos,
        limit=args.limit,
        merge=args.merge,
        dry_run=args.dry_run,
        poll_interval_override=args.poll_interval,
        max_runtime_override=args.max_runtime,
    )


def run_fleet_review_queue(args: argparse.Namespace) -> CommandResult:
    per_repo: dict[str, Any] = {}
    errors: list[dict[str, str]] = []

    for repo in read_fleet_registry(args.fleet_dir).select():
        if repo.read_retired():
            continue
        try:
            if repo.repo_root is None:
                raise RepoNotFoundError(f"Repo root not recorded for {repo.key}")
            repo_root = repo.repo_root
            if not repo_root.exists():
                raise RepoNotFoundError(f"Repo root does not exist: {repo_root}")

            config = repo.load_config()
            if isinstance(config, Unresolved):
                if config.error is not None:
                    raise config.error
                raise RepoNotFoundError(f"Repo root does not exist: {repo_root}")
            paths = runtime_paths(repo_root, config.runtime.state_dir)
            gh = github_client_for(repo_root, config, github=GitHub, dry_run=True)
            app = OrchestratorApp(
                repo_root, paths, config, gh, dry_run=True, fleet_dir_override=args.fleet_dir
            )
            result = app.review_queue()
            per_repo[repo.key] = result.data
        except Exception as exc:  # noqa: BLE001 - one repo's failure is its error row
            errors.append({"repo_key": repo.key, "error": str(exc)})

    return CommandResult(
        ok=not errors,
        message=f"fleet review queue: {len(per_repo)} repo(s), {len(errors)} error(s)",
        data={"repos": per_repo, "errors": errors},
    )


def run_fleet_operator_queue(args: argparse.Namespace) -> CommandResult:
    per_repo: dict[str, Any] = {}
    errors: list[dict[str, str]] = []

    for repo in read_fleet_registry(args.fleet_dir).select():
        if repo.read_retired():
            continue
        try:
            if repo.repo_root is None:
                raise RepoNotFoundError(f"Repo root not recorded for {repo.key}")
            repo_root = repo.repo_root
            if not repo_root.exists():
                raise RepoNotFoundError(f"Repo root does not exist: {repo_root}")

            config = repo.load_config()
            if isinstance(config, Unresolved):
                if config.error is not None:
                    raise config.error
                raise RepoNotFoundError(f"Repo root does not exist: {repo_root}")
            paths = runtime_paths(repo_root, config.runtime.state_dir)
            gh = github_client_for(repo_root, config, github=GitHub, dry_run=True)
            app = OrchestratorApp(
                repo_root, paths, config, gh, dry_run=True, fleet_dir_override=args.fleet_dir
            )
            result = app.operator_queue()
            per_repo[repo.key] = result.data
        except Exception as exc:  # noqa: BLE001 - one repo's failure is its error row
            errors.append({"repo_key": repo.key, "error": str(exc)})

    return CommandResult(
        ok=not errors,
        message=f"fleet operator queue: {len(per_repo)} repo(s), {len(errors)} error(s)",
        data={"repos": per_repo, "errors": errors},
    )


def run_command(app: OrchestratorApp, args: argparse.Namespace) -> CommandResult:
    if args.command == "roll-call":
        return app.status(use_cache=not getattr(args, "no_cache", False))
    if args.command == "bootstrap-labels":
        return app.bootstrap_labels()
    if args.command == "intake":
        return app.intake()
    if args.command == "claim":
        return app.claim(args.issue, release=args.release)
    if args.command == "mop-up":
        return app.reconcile(fix=args.fix)
    if args.command == "work":
        return app.dispatch(args.limit, only_issues=args.issues)
    if args.command == "review-queue":
        return app.review_queue()
    if args.command == "operator-queue":
        return app.operator_queue()
    if args.command == "why-charlie-hate":
        force_rereview = bool(getattr(args, "force_rereview", False))
        if not force_rereview:
            refusal = app.review_verdict_guard(args.pr)
            if refusal is not None:
                return refusal
        return app.review(args.pr, force=force_rereview)
    if args.command == "verdict":
        try:
            return app.record_review(
                args.pr,
                args.decision,
                summary=args.summary,
                summary_file=args.summary_file,
                comment=args.comment,
                reviewed_head=args.reviewed_head,
                verdict_provenance="operator_manual",
                allow_stale_head=True,
            )
        except OSError as exc:
            return CommandResult(False, f"OS error: {exc}", {})
    if args.command == "unescalate":
        try:
            return app.unescalate(args.pr, args.issue, dry_run=args.dry_run, requeue=args.requeue)
        except OSError as exc:
            return CommandResult(False, f"OS error: {exc}", {})
    if args.command == "merge-check":
        return app.merge_check(args.pr)
    if args.command == "merge-authorize":
        return app.merge_authorize(args.pr, args.reason or "", by=args.by, sha=args.sha)
    if args.command == "ship-it":
        return app.merge_ready(args.pr, merge=args.merge)
    if args.command == "tripwire":
        if args.tripwire_command == "ack":
            return app.ack_unauthorized_merge(args.pr, args.reason or "", by=args.by)
        if args.tripwire_command == "status":
            return app.tripwire_status()
        return CommandResult(False, f"unknown tripwire command: {args.tripwire_command}", {})
    if args.command == "reap-reviews":
        return app.reap_reviews(limit=args.limit)
    if args.command == "bash-rats":
        from .supervise import run_supervised, try_acquire_supervisor_lock

        if args.once:
            lock_path = layout.supervisor_lock_path(app.paths.root)
            lock = try_acquire_supervisor_lock(lock_path)
            if lock is None:
                return CommandResult(
                    False,
                    "supervisor already running (supervisor.lock held)",
                    {},
                )
            try:
                return app.loop(args.limit, merge=args.merge)
            finally:
                lock.release()
        return run_supervised(
            app,
            limit=args.limit,
            merge=args.merge,
            poll_interval_override=args.poll_interval,
            max_runtime_override=args.max_runtime,
        )
    return CommandResult(False, f"unknown command: {args.command}", {})


def _render_backlog_reachability(reachability: Any) -> str:
    if not isinstance(reachability, dict):
        return ""
    if not reachability.get("observed"):
        return "  [backlog not observed]"

    notes: list[str] = []
    if reachability.get("consistent") is False:
        notes.append("INCONSISTENT backlog fetch (missing ready-labelled issues)")

    open_total = int(reachability.get("open_total") or 0)
    dispatchable = int(reachability.get("dispatchable") or 0)
    if open_total and not dispatchable:
        reasons = ", ".join(
            f"{reason}={reachability[reason]}"
            for reason in (
                "missing_ready",
                "parked_unready",
                "terminal_label",
                "active_label",
                "other_host",
                "operator_claimed",
                "blocked_by_open_dependency",
                "mention_covered_awaiting_operator",
                "unidentified",
            )
            if reachability.get(reason)
        )
        if not reasons:
            reasons = "no reason recorded -- classifier bug"
        notes.append(f"!! {open_total} open, 0 dispatchable ({reasons})")

    return "  " + "; ".join(notes) if notes else ""


def _render_api_worker_report(data: dict[str, Any]) -> None:
    report = data.get("api_worker_report")
    if isinstance(report, dict) and report.get("line"):
        print(f"  {report['line']}")


def print_result(result: CommandResult, *, json_output: bool) -> None:
    payload: dict[str, Any] = {"ok": result.ok, "message": result.message, "data": result.data}
    if json_output:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
        return
    print(result.message)
    if result.data:
        print(json.dumps(result.data, indent=2, sort_keys=True, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = sys.argv[1:] if argv is None else list(argv)
    json_output = "--json" in raw_argv
    args = parser.parse_args([arg for arg in raw_argv if arg != "--json"])
    args.json_output = json_output or args.json_output

    configure_logging(verbose=getattr(args, "verbose", False))
    refusal = refuse_pass_while_paused(args)
    if refusal is not None:
        print_result(refusal, json_output=args.json_output)
        return EXIT_FLEET_PAUSED
    try:
        if args.command == "doctor":
            result = run_doctor_command(args)
        elif args.command == "fleet":
            if args.fleet_command == "status":
                result = run_fleet_status(args)
            elif args.fleet_command == "retire":
                result = run_fleet_retire(args)
            elif args.fleet_command == "unretire":
                result = run_fleet_unretire(args)
            elif args.fleet_command == "review-queue":
                result = run_fleet_review_queue(args)
            elif args.fleet_command == "operator-queue":
                result = run_fleet_operator_queue(args)
            elif args.fleet_command == "work":
                result = run_fleet_work(args)
            elif args.fleet_command == "bash-rats":
                result = run_fleet_bash_rats(args)
            elif args.fleet_command == "supervise":
                raise_supervisor_to_normal()
                result = run_fleet_supervise_command(args)
            elif args.fleet_command == "supervise-loop":
                raise_supervisor_to_normal()
                result = run_fleet_supervise_loop(
                    supervise_args=tuple(args.supervise_args),
                    max_relaunches=args.max_relaunches,
                    fleet_dir_override=args.fleet_dir,
                )
            elif args.fleet_command == "stop":
                result = run_fleet_stop(args)
            elif args.fleet_command == "pause":
                result = run_fleet_pause(args)
            elif args.fleet_command == "resume":
                result = run_fleet_resume(args)
            else:
                result = CommandResult(False, f"unknown fleet command: {args.fleet_command}", {})
        elif args.command == "runners":
            if args.runners_command == "status":
                result = run_runners_status(args)
            elif args.runners_command == "shadow-status":
                result = run_runners_shadow_status(args)
            elif args.runners_command == "ensure-started":
                result = run_runners_ensure_started(args)
            elif args.runners_command == "scale-down":
                result = run_runners_scale_down(args)
            elif args.runners_command == "autoscale":
                result = run_runners_autoscale(args)
            elif args.runners_command == "provision":
                result = run_runners_provision(args)
            elif args.runners_command == "allocate":
                result = run_runners_allocate(args)
            else:
                result = CommandResult(
                    False, f"unknown runners command: {args.runners_command}", {}
                )
        elif args.command == DASHBOARD_COMMAND:
            result = run_dashboard_command(args)
        elif args.command == GANG_COMMAND:
            result = run_gang_command(args)
        elif args.command == SCHEME_COMMAND:
            result = run_scheme_command(args)
        elif args.command == "worktree-clean":
            result = run_worktree_clean_command(args)
        elif args.command == "migrate-state-dir":
            result = run_migrate_state_dir_command(args)
        elif args.command == "closing-keyword-check":
            result = run_closing_keyword_check_command(args)
        elif args.command == "mojibake-check":
            result = run_mojibake_check_command(args)
        elif args.command == "private-slug-check":
            result = run_private_slug_check_command(args)
        elif args.command == "ast-equivalence-check":
            result = run_ast_equivalence_check_command(args)
        elif args.command == "collect-only-check":
            result = run_collect_only_check_command(args)
        elif args.command == "junit-recorded-check":
            result = run_junit_recorded_check_command(args)
        elif args.command == "experiment-report":
            result = run_experiment_report_command(args)
        elif args.command == "wait-pr":
            result = run_wait_pr_command(args)
        elif args.command == "lint-issue":
            result = run_lint_issue_command(args)
        else:
            app = build_app(args)
            result = run_command(app, args)
    except RepoNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except GitHubError as exc:
        print(f"GitHub error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"OS error: {exc}", file=sys.stderr)
        return 2
    except StateLockBusy as exc:
        print(f"state lock busy: {exc}", file=sys.stderr)
        return 2
    except (ConfigError, ValueError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except yaml.YAMLError as exc:
        print(f"YAML error: {exc}", file=sys.stderr)
        return 2

    if args.command == "fleet" and not json_output:
        if args.fleet_command in ("review-queue", "operator-queue"):
            for line in render_fleet_queue(result.data, fleet_command=args.fleet_command):
                print(line)
        else:
            print(result.message)
        if args.fleet_command == "status":
            repos = result.data.get("repos", {})
            for repo_key, repo_data in sorted(repos.items()):
                ready = repo_data.get("ready_issue_count", 0)
                active = repo_data.get("active_issue_count", 0)
                blocked = len(repo_data.get("blocked", []))
                stalled = len(repo_data.get("stalled", []))
                line = (
                    f"  {repo_key}: {ready} ready, {active} active, "
                    f"{blocked} blocked, {stalled} stalled"
                )
                suffix = _render_backlog_reachability(repo_data.get("backlog_reachability"))
                print(line + suffix)
                cache_age = repo_data.get("cache_age_seconds")
                if cache_age is not None:
                    print(f"    (cached, {cache_age:.0f}s old)")
            errors = result.data.get("errors", [])
            if errors:
                print("Errors:")
                for error in errors:
                    print(f"  {error['repo_key']}: {error['error']}")
            stale = result.data.get("stale", [])
            if stale:
                print("Stale:")
                for entry in stale:
                    print(f"  {entry['repo_key']}: {entry['repo_root']}")
            _render_api_worker_report(result.data)
        elif args.fleet_command in ("work", "bash-rats"):
            repos = result.data.get("repos", {})
            for repo_key, repo_data in sorted(repos.items()):
                ok = repo_data.get("ok", True)
                status = "OK" if ok else "FAILED"
                if repo_data.get("pass_skipped"):
                    status = "SKIPPED"
                print(f"  {repo_key}: {status}")
                if status != "OK" and repo_data.get("message"):
                    print(f"    {repo_data['message']}")
            digest = result.data.get("digest", {})
            event_count = digest.get("count", 0)
            orphan_sweep_calls = digest.get("orphan_sweep_calls", 0)
            print(
                f"  Digest: {event_count} attention event(s), {orphan_sweep_calls} orphan sweep call(s)"
            )
            _render_api_worker_report(result.data)
    elif args.command == "runners" and not json_output:
        print(result.message)
        if args.runners_command == "shadow-status" and result.ok:
            render_runners_shadow_status(result)
        else:
            render_runners_pool_result(result, args.runners_command)
    elif args.command == "wait-pr" and not args.json_output:
        print(result.message)
    elif args.command == "lint-issue" and not args.json_output:
        print(json.dumps(result.data, indent=2, sort_keys=True, default=str))
    else:
        print_result(result, json_output=args.json_output)

    if isinstance(result.data, dict) and "wait_pr_exit_code" in result.data:
        return int(result.data["wait_pr_exit_code"])

    if isinstance(result.data, dict) and result.data.get("restart_requested"):
        return EXIT_RESTART_REQUESTED

    if isinstance(result.data, dict) and result.data.get("preflight_refused"):
        return PREFLIGHT_REFUSAL_EXIT_CODE

    if isinstance(result.data, dict) and result.data.get("fleet_paused"):
        return EXIT_FLEET_PAUSED

    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover - exercised by subprocess test
    raise SystemExit(main())
