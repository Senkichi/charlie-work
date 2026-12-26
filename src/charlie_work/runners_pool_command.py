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
    runners_sub.add_parser("status")


def register_runners_pool_subparsers(runners_sub: argparse._SubParsersAction) -> None:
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
    from .cli import bootstrap_command

    ctx = bootstrap_command(args)

    if not ctx.config.runner_scaling.enabled:
        return CommandResult(
            ok=False,
            message="runner_scaling feature is not enabled in config",
            data={},
        )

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

    dry_run = getattr(args, "dry_run", False)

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

    state = observe_runner_pool(
        ctx.gh.ci_fleet_client(),
        ctx.config.runner_scaling,
        state_dir=ctx.paths.root,
        dry_run=dry_run,
    )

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

    in_cooldown = is_in_cooldown(ctx.paths.root, ctx.config.runner_scaling.cooldown_minutes)
    is_idle_for_duration = is_pool_idle_for_minutes(
        ctx.paths.root, ctx.config.runner_scaling.idle_scale_down_minutes
    )

    decision = decide_autoscale(
        state,
        ctx.config.runner_scaling,
        fleet_totals=fleet_totals,
        in_cooldown=in_cooldown,
        is_idle_for_duration=is_idle_for_duration,
    )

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
                    "skipped_repos": skipped_repos,
                }
                if fleet_totals
                else None,
            },
        )

    if decision.action == ScaleAction.UP:
        from ci_fleet.charlie_work_adapter import provision_runner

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
