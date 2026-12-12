"""``charlie runners provision`` and ``charlie runners allocate``.

The parser registration and handlers for the two ``charlie runners``
commands moved out of ``cli.py`` (issue #3254) under the same ``*_command``
convention as ``runners_pool_command`` (#3252) and
``runners_shadow_status_command`` (#3248): ``cli.py`` keeps a one-line call
to ``register_runners_provision_allocate_subparsers`` inside
``build_parser`` -- directly after ``register_runners_pool_subparsers``, at
the position the inline registrations occupied, so ``--help`` ordering is
unchanged -- and imports the two ``run_runners_*`` handlers for its
dispatcher.
"""

from __future__ import annotations

import argparse
from typing import Any

from ci_fleet.charlie_work_adapter import (
    CLI_ALLOCATION_SOURCE,
    FleetTotals,
    ScaleAction,
    decide_autoscale,
    format_runner_pool_state,
    is_in_cooldown,
    observe_runner_pool,
    plan_summary,
)

from .ci_fleet_provisioning_client import ProvisioningGitHubClient
from .command_result import CommandResult
from .config import ConfigError
from .fleet_dispatch import run_allocation_pass_with_ci_fleet_guard
from .fleet_registry import count_fleet_runners
from .paths import RepoNotFoundError


def register_runners_provision_allocate_subparsers(
    runners_sub: argparse._SubParsersAction,
) -> None:
    """Register ``provision`` and ``allocate`` on ``runners_sub``.

    Called by ``cli.build_parser`` at the position the inline registrations
    occupied before the move (issue #3254), directly after
    ``register_runners_pool_subparsers``, so ``--help`` ordering is
    unchanged.
    """
    # Function-local: ``cli`` imports this module to wire its parser, so a
    # module-level ``from .cli import _add_dry_run`` would be circular
    # (issue #3254).
    from .cli import _add_dry_run

    provision_parser = runners_sub.add_parser(
        "provision",
        help=(
            "Manually provision one new runner when the pool is starved, reusing "
            "decide_autoscale()'s guardrails (max_runners, RAM headroom, cooldown). "
            "Scale-up only: never scales down. Issue #826."
        ),
    )
    _add_dry_run(provision_parser)
    provision_parser.add_argument(
        "--fleet-wide", action="store_true", help="Use fleet-wide runner counts for guardrails"
    )
    allocate_parser = runners_sub.add_parser(
        "allocate",
        help=(
            "Rebalance this host's running runner listeners across every repo "
            "with runners registered under managed_root, by live queue demand"
        ),
    )
    _add_dry_run(allocate_parser)


def run_runners_provision(args: argparse.Namespace) -> CommandResult:
    """Manually provision one new runner when the pool is starved (issue #826).

    Scale-up only. Reuses ``decide_autoscale()``'s guardrails — max_runners,
    RAM headroom, cooldown, CPU threshold — so the manual trigger cannot
    bypass a ceiling that the unattended path would respect. Deliberately
    never scales down: ``provision`` is an "add capacity" button, not a
    second autoscale. If ``decide_autoscale`` returns ``ScaleAction.DOWN``,
    the command reports the decision and exits without action.

    Operator ruling (2026-08-13): approved as manual-trigger only, NOT
    unattended autoscale. ``runner_scaling.enabled`` remaining false (the
    code default) is a hard refusal — the operator must opt in by setting
    the ``runner_scaling`` section (``enabled``, ``managed_root``,
    ``package_zip``) in config before this command can act.

    Provisioning stays on its own cadence and must not start or stop
    listeners — ``charlie runners allocate`` remains the only controller of
    which listeners run. This command only adds registrations via
    ``provision_runner``; it never calls ``scale_down_idle_runners``.
    """
    # Function-local: ``cli`` imports this module to wire its parser, so a
    # module-level ``from .cli import bootstrap_command`` would be circular
    # (issue #3254).
    from .cli import bootstrap_command

    ctx = bootstrap_command(args)

    if not ctx.config.runner_scaling.enabled:
        return CommandResult(
            ok=False,
            message="runner_scaling feature is not enabled in config",
            data={},
        )

    dry_run = getattr(args, "dry_run", False)
    fleet_wide = getattr(args, "fleet_wide", False)

    # Observe current pool state
    state = observe_runner_pool(
        ctx.gh.ci_fleet_client(),
        ctx.config.runner_scaling,
        state_dir=ctx.paths.root,
        dry_run=dry_run,
    )

    # Load fleet-wide totals if requested — same guardrail source as autoscale
    fleet_totals: FleetTotals | None = None
    skipped_repos: list[str] = []
    if fleet_wide:
        total_runners, total_busy_runners, skipped_repos = count_fleet_runners(
            args.fleet_dir, runtime=ctx.config.runtime
        )
        fleet_totals = FleetTotals(
            total_runners=total_runners,
            total_busy_runners=total_busy_runners,
        )

    # Check cooldown — a guardrail decide_autoscale also enforces internally,
    # but surfacing it here lets the operator see the reason without digging
    # through the decision's ``reason`` string.
    in_cooldown = is_in_cooldown(ctx.paths.root, ctx.config.runner_scaling.cooldown_minutes)

    # is_idle_for_duration is a scale-down input only. Provision is scale-up
    # only, so it is always False here — passing True would let decide_autoscale
    # return DOWN, which this command would then refuse to act on anyway.
    # Hardcoding False is not a hardcoded element (rule #9): it is the correct
    # value for an input this command does not use, not a list of things to
    # manage.
    decision = decide_autoscale(
        state,
        ctx.config.runner_scaling,
        fleet_totals=fleet_totals,
        in_cooldown=in_cooldown,
        is_idle_for_duration=False,
    )

    # Provision is scale-up only. A DOWN decision is reported but not acted
    # on — this command must not become a second scale-down path that fights
    # allocation's hysteresis or autoscale's idle detection.
    if decision.action == ScaleAction.DOWN:
        return CommandResult(
            ok=True,
            message=(
                f"provision: scale-down declined (provision is scale-up only) - {decision.reason}"
            ),
            data={
                "decision": {
                    "action": decision.action.value,
                    "count": decision.count,
                    "reason": decision.reason,
                },
                "declined": True,
            },
        )

    # In dry-run mode, return the decision without executing
    if dry_run or decision.action != ScaleAction.UP:
        return CommandResult(
            ok=True,
            message=f"provision: no action - {decision.reason}",
            data={
                "decision": {
                    "action": decision.action.value,
                    "count": decision.count,
                    "reason": decision.reason,
                },
                "state": format_runner_pool_state(state),
                "fleet_totals": {
                    "total_runners": fleet_totals.total_runners if fleet_totals else 0,
                    "total_busy_runners": fleet_totals.total_busy_runners if fleet_totals else 0,
                    "skipped_repos": skipped_repos,
                }
                if fleet_totals
                else None,
            },
        )

    # Execute the scale-up
    from ci_fleet.charlie_work_adapter import provision_runner

    # Affinity knobs sourced from runner_allocation, same as autoscale.
    # 0/0 (the section's defaults) is a no-op downstream.
    result = provision_runner(
        ProvisioningGitHubClient(ctx.gh),
        ctx.config.runner_scaling,
        state.busy_runners,
        dry_run=False,
        reserved_threads=ctx.config.runner_allocation.reserved_threads,
        threads_per_slot=ctx.config.runner_allocation.threads_per_slot,
    )
    if result.ok:
        from ci_fleet.charlie_work_adapter import record_scale_event

        record_scale_event(ctx.paths.root, "up")
        return CommandResult(
            ok=True,
            message=f"provision: scaled up - {decision.reason}",
            data={
                "decision": {
                    "action": decision.action.value,
                    "count": decision.count,
                    "reason": decision.reason,
                },
                "provisioning": {
                    "runner_name": result.runner_name,
                    "runner_dir": str(result.runner_dir) if result.runner_dir else None,
                },
            },
        )
    else:
        return CommandResult(
            ok=False,
            message=f"provision: scale up failed - {result.error}",
            data={
                "decision": {
                    "action": decision.action.value,
                    "count": decision.count,
                    "reason": decision.reason,
                },
                "error": result.error,
            },
        )


def run_runners_allocate(args: argparse.Namespace) -> CommandResult:
    """Rebalance running runner listeners across repos by live queue demand.

    Unlike ``runners autoscale``, which grows or shrinks *this* repo's pool,
    this command is host-wide: it discovers every repo with runners registered
    under ``managed_root`` and redistributes one shared budget of running
    listeners between them. Registration is never touched — slots move by
    starting and stopping already-configured listeners.

    Returns an error if the runner_allocation feature is not enabled.
    """
    # Function-local: ``cli`` imports this module to wire its parser, so a
    # module-level ``from .cli import ...`` would be circular (issue #3254).
    # These names are resolved on ``cli`` rather than their defining modules
    # because the allocate tests patch them on ``charlie_work.cli``.
    from .cli import GitHub, find_repo_root, load_layered_config, runtime_paths

    repo_root = find_repo_root(args.repo, explicit=args.repo is not None)
    # runner_allocation is a fleet-wide knob declared in the global fleet config
    # layer. An unreachable global layer silently flips it to its dataclass
    # default (enabled=False), and this command would then report "not enabled"
    # -- the exact #623 silent-disable failure. Require the global layer and
    # fail loudly instead, so an unready volume is distinguishable from a
    # fleet that genuinely opted out of runner allocation.
    try:
        config = load_layered_config(
            repo_root,
            args.config,
            fleet_dir_override=args.fleet_dir,
            require_global=True,
        )
    except (ConfigError, RepoNotFoundError) as exc:
        return CommandResult(
            ok=False,
            message=f"config load failed, cannot decide runner_allocation: {exc}",
            data={},
        )
    paths = runtime_paths(repo_root, config.runtime.state_dir)

    if not config.runner_allocation.enabled:
        return CommandResult(
            ok=False,
            message="runner_allocation feature is not enabled in config",
            data={},
        )

    dry_run = getattr(args, "dry_run", False)
    gh = GitHub(repo_root=repo_root, runtime=config.runtime, dry_run=dry_run)

    # Issue #927: `charlie runners allocate` is the operator path to the same
    # actuation the supervisor prologue guards -- run_allocation_pass_with_ci_fleet_guard
    # is the single point of enforcement, so this command inherits the dirty-worktree
    # guard by construction instead of needing its own copy of the check.
    result, dirty_check = run_allocation_pass_with_ci_fleet_guard(
        gh.ci_fleet_client(),
        config.runner_allocation,
        managed_root_fallback=config.runner_scaling.managed_root,
        fleet_dir_override=args.fleet_dir,
        state_path=paths.state_file,
        dry_run=dry_run,
        source=CLI_ALLOCATION_SOURCE,
        full_pass_interval_seconds=config.supervisor.full_pass_interval_seconds,
    )
    dry_run_forced = dirty_check.is_dirty
    effective_dry_run = dry_run or dry_run_forced

    if result.error:
        return CommandResult(ok=False, message=f"allocate: {result.error}", data={})

    data: dict[str, Any] = {
        "dry_run": effective_dry_run,
        "notes": list(result.notes),
        "applied": [
            {
                "repo": r.change.repo,
                "runner": r.change.runner_name,
                "action": r.change.action.value,
                "ok": r.ok,
                "message": r.message,
            }
            for r in result.results
        ],
    }
    if dry_run_forced:
        data["ci_fleet_worktree_dirty"] = {
            "ci_fleet_root": str(dirty_check.repo_root),
            "dirty_paths": list(dirty_check.dirty_paths),
        }
    if result.plan is not None:
        data["plan"] = plan_summary(result.plan)

    if result.skipped:
        return CommandResult(
            ok=True,
            message=f"allocate: no action - {'; '.join(result.notes) or 'nothing to do'}",
            data=data,
        )

    if dry_run_forced:
        prefix = "would "
        dirty_paths_text = "; ".join(dirty_check.dirty_paths)
        guard_suffix = (
            f" (forced dry-run: ci_fleet dependency tree at {dirty_check.repo_root} "
            f"has uncommitted changes: {dirty_paths_text})"
        )
    else:
        prefix = "would " if dry_run else ""
        guard_suffix = ""
    return CommandResult(
        ok=result.ok,
        message=(
            f"allocate: {prefix}start {result.started}, {prefix}park {result.parked} "
            f"(budget {result.plan.budget if result.plan else 0})" + guard_suffix
        ),
        data=data,
    )
