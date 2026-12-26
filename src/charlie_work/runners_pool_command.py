"""``charlie runners`` pool commands: status, ensure-started, scale-down, autoscale.

The parser registration, handlers, and human-readable rendering for the four
``charlie runners`` pool commands, moved out of ``cli.py`` (issue #3252) under
the same ``*_command`` convention as ``runners_shadow_status_command``:
``cli.py`` calls ``register_runners_status_subparser`` before the
shadow-status registration and ``register_runners_pool_subparsers`` after it
inside ``build_parser`` -- the split exists only because ``shadow-status``
sits between ``status`` and ``ensure-started`` in ``--help`` ordering, which
is unchanged. ``cli.py`` also imports the four ``run_runners_*`` handlers for
its dispatcher and calls ``render_runners_pool_result`` from ``main`` after
printing ``result.message``.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from ci_fleet.charlie_work_adapter import (
    FleetTotals,
    ScaleAction,
    decide_autoscale,
    ensure_runners_started,
    format_runner_pool_state,
    is_in_cooldown,
    is_pool_idle_for_minutes,
    observe_runner_pool,
    scale_down_idle_runners,
)

from .ci_fleet_provisioning_client import ProvisioningGitHubClient
from .command_result import CommandResult
from .fleet_registry import count_fleet_runners
from .github import GitHubError


def register_runners_status_subparser(runners_sub: argparse._SubParsersAction) -> None:
    """Register the ``runners status`` subcommand on ``runners_sub``.

    Called by ``cli.build_parser`` at the position the inline registration
    occupied before the move (issue #3252), before ``shadow-status``, so
    ``--help`` ordering is unchanged.
    """
    runners_sub.add_parser("status")


def register_runners_pool_subparsers(runners_sub: argparse._SubParsersAction) -> None:
    """Register ``ensure-started``/``scale-down``/``autoscale`` on ``runners_sub``.

    Called by ``cli.build_parser`` at the position the inline registrations
    occupied before the move (issue #3252), after ``shadow-status``, so
    ``--help`` ordering is unchanged.
    """
    # Function-local: ``cli`` imports this module to wire its parser, so a
    # module-level ``from .cli import _add_dry_run`` would be circular
    # (issue #3252).
    from .cli import _add_dry_run

    ensure_started_parser = runners_sub.add_parser("ensure-started")
    _add_dry_run(ensure_started_parser)
    ensure_started_parser.add_argument(
        "--force",
        action="store_true",
        dest="force",
        help=(
            "Bypass the runner_allocation single-controller guard. By default "
            "ensure-started refuses to run when runner_allocation.enabled is true, "
            "because relaunching every not-running listener silently undoes slot "
            "parking and burns a full demand_idle_samples hysteresis window "
            "reconverging. Use this only for a deliberate manual recovery that "
            "runners allocate cannot do; otherwise prefer `charlie runners allocate`."
        ),
    )
    scale_down_parser = runners_sub.add_parser("scale-down")
    _add_dry_run(scale_down_parser)
    autoscale_parser = runners_sub.add_parser("autoscale")
    _add_dry_run(autoscale_parser)
    autoscale_parser.add_argument(
        "--fleet-wide", action="store_true", help="Use fleet-wide runner counts for guardrails"
    )


def run_runners_status(args: argparse.Namespace) -> CommandResult:
    """Run runner pool status for the current repository.

    This is a read-only command that:
    - Loads the runner scaling configuration
    - Observes the runner pool state via GitHub API and host metrics
    - Returns formatted pool state with pressure classification
    - Saves pool samples for idle detection

    Returns an error if the runner_scaling feature is not enabled.
    """
    # Function-local: ``cli`` imports this module to wire its parser, so a
    # module-level ``from .cli import bootstrap_command`` would be circular
    # (issue #3252).
    from .cli import bootstrap_command

    ctx = bootstrap_command(args)

    if not ctx.config.runner_scaling.enabled:
        return CommandResult(
            ok=False,
            message="runner_scaling feature is not enabled in config",
            data={},
        )

    try:
        pool_state = observe_runner_pool(
            ctx.gh.ci_fleet_client(),
            ctx.config.runner_scaling,
            state_dir=ctx.paths.root,
            dry_run=args.dry_run,
        )
        formatted = format_runner_pool_state(pool_state)
        return CommandResult(
            ok=True,
            message="runners status complete",
            data=formatted,
        )
    except GitHubError as exc:
        return CommandResult(
            ok=False,
            message=f"GitHub API error: {exc}",
            data={},
        )
    except Exception as exc:
        return CommandResult(
            ok=False,
            message=f"runners status failed: {exc}",
            data={},
        )


def run_runners_ensure_started(args: argparse.Namespace) -> CommandResult:
    """Ensure all configured managed runners are running.

    This command:
    - Loads the runner scaling configuration
    - Discovers managed runners under managed_root
    - Relaunches any configured-but-not-running managed runner
    - Returns the number of runners started and status messages

    Returns an error if the runner_scaling feature is not enabled.

    Single-controller guard: when ``runner_allocation.enabled`` is true, this
    command refuses unless ``--force`` is passed. ``ensure_runner_running``
    relaunches any runner where ``not is_runner_launched(...)`` -- exactly the
    state a deliberately parked slot is in -- so running it while allocation
    is enabled restarts every parked listener and silently undoes
    ``runners allocate``'s parking, burning a full ``demand_idle_samples``
    hysteresis window reconverging (CLAUDE.md: "``charlie runners allocate``
    is the only thing allowed to decide which listeners run"). The guard
    enforces that invariant at one boundary rather than documenting it.
    """
    # Function-local: ``cli`` imports this module to wire its parser, so a
    # module-level ``from .cli import bootstrap_command`` would be circular
    # (issue #3252).
    from .cli import bootstrap_command

    ctx = bootstrap_command(args)

    if not ctx.config.runner_scaling.enabled:
        return CommandResult(
            ok=False,
            message="runner_scaling feature is not enabled in config",
            data={},
        )

    # Single-controller guard (issue #598): when runner_allocation is enabled,
    # `runners allocate` owns the set of running listeners. ensure-started would
    # relaunch every parked slot (a parked slot is exactly a configured-but-
    # not-running listener), silently undoing allocation and burning a full
    # demand_idle_samples hysteresis window reconverging. Refuse and point at
    # the single controller; --force is the explicit escape hatch for a
    # deliberate manual recovery that allocate cannot do.
    force = getattr(args, "force", False)
    if ctx.config.runner_allocation.enabled and not force:
        return CommandResult(
            ok=False,
            message=(
                "runner_allocation is enabled: `charlie runners allocate` owns "
                "which listeners run. ensure-started would relaunch every parked "
                "slot and silently undo allocation. Re-run with --force only for "
                "a deliberate manual recovery that allocate cannot do."
            ),
            data={"runner_allocation_enabled": True},
        )

    if not ctx.config.runner_scaling.managed_root:
        return CommandResult(
            ok=False,
            message="runner_scaling.managed_root is not configured",
            data={},
        )

    managed_root = Path(ctx.config.runner_scaling.managed_root)
    if not managed_root.exists():
        return CommandResult(
            ok=False,
            message=f"managed_root does not exist: {managed_root}",
            data={},
        )

    # Use subparser-specific dry_run flag if available, otherwise fall back to global
    dry_run = getattr(args, "dry_run", False)

    # ci-fleet 0.8.4 (R-16) refuses every launch it cannot prove is for a
    # private repo, and with no client it can prove nothing, so it would
    # refuse them all. The context's client gives the guard a way to read
    # each repo's visibility.
    started_count, messages = ensure_runners_started(
        managed_root,
        ctx.config.runner_scaling.runner_dir_prefix,
        ctx.config.runner_scaling,
        dry_run=dry_run,
        gh=ctx.gh.ci_fleet_client(),
    )

    return CommandResult(
        ok=True,
        message=f"runners ensure-started: {started_count} runner(s) started",
        data={"started_count": started_count, "messages": messages},
    )


def run_runners_scale_down(args: argparse.Namespace) -> CommandResult:
    """Scale down idle runners by gracefully removing them.

    This command:
    - Loads the runner scaling configuration
    - Checks if the pool has been idle for the required duration
    - Checks if we are in the cooldown period
    - Gracefully removes one idle runner if conditions are met
    - Returns the number of runners removed and any error messages

    Returns an error if the runner_scaling feature is not enabled.
    """
    # Function-local: ``cli`` imports this module to wire its parser, so a
    # module-level ``from .cli import bootstrap_command`` would be circular
    # (issue #3252).
    from .cli import bootstrap_command

    ctx = bootstrap_command(args)

    if not ctx.config.runner_scaling.enabled:
        return CommandResult(
            ok=False,
            message="runner_scaling feature is not enabled in config",
            data={},
        )

    if not ctx.config.runner_scaling.managed_root:
        return CommandResult(
            ok=False,
            message="runner_scaling.managed_root is not configured",
            data={},
        )

    managed_root = Path(ctx.config.runner_scaling.managed_root)
    if not managed_root.exists():
        return CommandResult(
            ok=False,
            message=f"managed_root does not exist: {managed_root}",
            data={},
        )

    # Use subparser-specific dry_run flag if available, otherwise fall back to global
    dry_run = getattr(args, "dry_run", False)

    removed_count, errors = scale_down_idle_runners(
        managed_root,
        ctx.config.runner_scaling.runner_dir_prefix,
        ProvisioningGitHubClient(ctx.gh),
        ctx.config.runner_scaling,
        ctx.paths.root,
        dry_run=dry_run,
    )

    return CommandResult(
        ok=removed_count > 0 or not errors,
        message=f"runners scale-down: {removed_count} runner(s) removed",
        data={"removed_count": removed_count, "errors": errors},
    )


def run_runners_autoscale(args: argparse.Namespace) -> CommandResult:
    """Run autoscale decision and execute scale actions.

    This command:
    - Loads the runner scaling configuration
    - Observes the current runner pool state
    - Optionally loads fleet-wide runner totals for cross-repo guardrails
    - Runs the pure decision function to determine scale action
    - Executes scale actions (provision or scale-down) if not in dry-run mode
    - Returns the decision and execution result

    Returns an error if the runner_scaling feature is not enabled.
    """
    # Function-local: ``cli`` imports this module to wire its parser, so a
    # module-level ``from .cli import bootstrap_command`` would be circular
    # (issue #3252).
    from .cli import bootstrap_command

    ctx = bootstrap_command(args)

    if not ctx.config.runner_scaling.enabled:
        return CommandResult(
            ok=False,
            message="runner_scaling feature is not enabled in config",
            data={},
        )

    # Use subparser-specific dry_run flag if available, otherwise fall back to global
    dry_run = getattr(args, "dry_run", False)
    fleet_wide = getattr(args, "fleet_wide", False)

    # Observe current pool state
    state = observe_runner_pool(
        ctx.gh.ci_fleet_client(),
        ctx.config.runner_scaling,
        state_dir=ctx.paths.root,
        dry_run=dry_run,
    )

    # Load fleet-wide totals if requested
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

    # Check cooldown and idle duration
    in_cooldown = is_in_cooldown(ctx.paths.root, ctx.config.runner_scaling.cooldown_minutes)
    is_idle_for_duration = is_pool_idle_for_minutes(
        ctx.paths.root, ctx.config.runner_scaling.idle_scale_down_minutes
    )

    # Run the pure decision function
    decision = decide_autoscale(
        state,
        ctx.config.runner_scaling,
        fleet_totals=fleet_totals,
        in_cooldown=in_cooldown,
        is_idle_for_duration=is_idle_for_duration,
    )

    # In dry-run mode, just return the decision
    if dry_run:
        return CommandResult(
            ok=True,
            message=f"autoscale decision: {decision.action.value}({decision.count}) - {decision.reason}",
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
                    # Repos whose runner count could not be read are an
                    # undercount in the guardrail above, so name them rather
                    # than letting the totals look authoritative.
                    "skipped_repos": skipped_repos,
                }
                if fleet_totals
                else None,
            },
        )

    # Execute the decision
    if decision.action == ScaleAction.UP:
        from ci_fleet.charlie_work_adapter import provision_runner

        # Affinity knobs (issue: ci_runners #92 companion) — sourced from the
        # same runner_allocation section launch_runner_listener's callers use,
        # never hardcoded. 0/0 (the section's defaults) is a no-op downstream.
        # Requires ci_runners #92 merged and deployed: the currently installed
        # ci_fleet.provision_runner does not yet accept these kwargs.
        result = provision_runner(
            ProvisioningGitHubClient(ctx.gh),
            ctx.config.runner_scaling,
            state.busy_runners,
            dry_run=False,
            reserved_threads=ctx.config.runner_allocation.reserved_threads,
            threads_per_slot=ctx.config.runner_allocation.threads_per_slot,
        )
        if result.ok:
            # Record scale event
            from ci_fleet.charlie_work_adapter import record_scale_event

            record_scale_event(ctx.paths.root, "up")
            return CommandResult(
                ok=True,
                message=f"autoscale: scaled up by {decision.count} - {decision.reason}",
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
                message=f"autoscale: scale up failed - {result.error}",
                data={
                    "decision": {
                        "action": decision.action.value,
                        "count": decision.count,
                        "reason": decision.reason,
                    },
                    "error": result.error,
                },
            )
    elif decision.action == ScaleAction.DOWN:
        managed_root = Path(ctx.config.runner_scaling.managed_root)
        if not managed_root.exists():
            return CommandResult(
                ok=False,
                message=f"managed_root does not exist: {managed_root}",
                data={},
            )

        removed_count, errors = scale_down_idle_runners(
            managed_root,
            ctx.config.runner_scaling.runner_dir_prefix,
            ProvisioningGitHubClient(ctx.gh),
            ctx.config.runner_scaling,
            ctx.paths.root,
            dry_run=False,
        )
        return CommandResult(
            ok=removed_count > 0 or not errors,
            message=f"autoscale: scaled down by {removed_count} - {decision.reason}",
            data={
                "decision": {
                    "action": decision.action.value,
                    "count": decision.count,
                    "reason": decision.reason,
                },
                "removed_count": removed_count,
                "errors": errors,
            },
        )
    else:
        # No action
        return CommandResult(
            ok=True,
            message=f"autoscale: no action - {decision.reason}",
            data={
                "decision": {
                    "action": decision.action.value,
                    "count": decision.count,
                    "reason": decision.reason,
                },
            },
        )


def render_runners_pool_result(result: CommandResult, runners_command: str) -> None:
    """Print the ``runners`` pool report for a status/ensure-started/scale-down/autoscale result.

    The four print branches ``main`` ran inline before the move (issue #3252),
    called after ``main`` prints ``result.message`` for every ``runners``
    command. ``runners_command`` names the subcommand; pool commands without a
    rendering (``provision``, ``allocate``) fall through and print nothing
    extra, exactly as the inline chain did.
    """
    if runners_command == "status" and result.ok:
        pool_size = result.data.get("pool_size", {})
        queue_depth = result.data.get("queue_depth", {})
        host_headroom = result.data.get("host_headroom", {})
        pressure = result.data.get("pressure", "unknown")
        print(
            f"  Pool: {pool_size.get('total', 0)} total, {pool_size.get('online', 0)} online, "
            f"{pool_size.get('busy', 0)} busy, {pool_size.get('idle', 0)} idle"
        )
        print(
            f"  Queue: {queue_depth.get('queued', 0)} queued, {queue_depth.get('in_progress', 0)} in progress"
        )
        print(
            f"  Host: {host_headroom.get('free_ram_gb', 0)} GB free RAM, {host_headroom.get('cpu_percent', 0)}% CPU"
        )
        print(f"  Pressure: {pressure}")
    elif runners_command == "ensure-started" and result.ok:
        started_count = result.data.get("started_count", 0)
        messages = result.data.get("messages", [])
        print(f"  Started: {started_count} runner(s)")
        for message in messages:
            print(f"  {message}")
    elif runners_command == "scale-down":
        removed_count = result.data.get("removed_count", 0)
        errors = result.data.get("errors", [])
        print(f"  Removed: {removed_count} runner(s)")
        if errors:
            print("  Errors:")
            for error in errors:
                print(f"    {error}")
    elif runners_command == "autoscale":
        decision = result.data.get("decision", {})
        action = decision.get("action", "unknown")
        count = decision.get("count", 0)
        reason = decision.get("reason", "")
        print(f"  Decision: {action}({count}) - {reason}")
        if action == "up" and result.ok:
            provisioning = result.data.get("provisioning", {})
            runner_name = provisioning.get("runner_name")
            runner_dir = provisioning.get("runner_dir")
            if runner_name:
                print(f"  Provisioned: {runner_name}")
            if runner_dir:
                print(f"  Directory: {runner_dir}")
        elif action == "down":
            removed_count = result.data.get("removed_count", 0)
            errors = result.data.get("errors", [])
            print(f"  Removed: {removed_count} runner(s)")
            if errors:
                print("  Errors:")
                for error in errors:
                    print(f"    {error}")
