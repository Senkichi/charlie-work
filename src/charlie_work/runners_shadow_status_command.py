from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
from typing import Any

from ci_fleet.charlie_work_adapter import (
    CLI_ALLOCATION_SOURCE,
    UNATTENDED_ALLOCATION_SOURCE,
)

from .command_result import CommandResult
from .fleet_paths import fleet_dir
from .instrumentation import query_events


def register_runners_shadow_status_subparser(
    runners_sub: argparse._SubParsersAction,
) -> None:
    runners_sub.add_parser(
        "shadow-status",
        help=(
            "Read-only report of the ci_fleet shadow-planner state: the "
            "actuating planner as of the last source='prologue' runner_allocation "
            "event, a newer source='cli' row if one is configured-but-not-yet-in-"
            "effect, and the shadow-vs-live agreement streak from the diff "
            "journal. Resolves both source locations itself (issue #909); no "
            "arguments to point them elsewhere."
        ),
    )


def run_runners_shadow_status(args: argparse.Namespace) -> CommandResult:
    from ci_fleet.diff_journal import (
        journal_path as shadow_journal_path,
        read_all as read_shadow_journal,
    )
    from ci_fleet.runner_allocation import SlotAction
    from ci_fleet.shadow_gate import (
        REQUIRED_CALENDAR_DAYS,
        REQUIRED_STREAK,
        evaluate as evaluate_shadow_gate,
    )

    from .cli import bootstrap_command

    ctx = bootstrap_command(args)

    data: dict[str, Any] = {}

    events_db_path = ctx.paths.root / "events.db"
    events_db_found = events_db_path.exists()
    data["events_db"] = {"path": str(events_db_path), "found": events_db_found}

    prologue_event: dict[str, Any] | None = None
    cli_event: dict[str, Any] | None = None
    cli_newer_than_prologue = False
    if events_db_found:
        allocation_events = query_events(ctx.paths.state_file, kind="runner_allocation")
        for event in reversed(allocation_events):
            source = event.get("payload", {}).get("source")
            if source == UNATTENDED_ALLOCATION_SOURCE and prologue_event is None:
                prologue_event = event
            elif source == CLI_ALLOCATION_SOURCE and cli_event is None:
                cli_event = event
                cli_newer_than_prologue = prologue_event is None
            if prologue_event is not None and cli_event is not None:
                break

    if prologue_event is not None:
        data["actuating"] = {
            "planner": prologue_event["payload"].get("actuating_planner"),
            "ts": prologue_event.get("ts"),
            "source": UNATTENDED_ALLOCATION_SOURCE,
        }
    else:
        data["actuating"] = None

    if cli_event is not None and cli_newer_than_prologue:
        data["configured_not_yet_in_effect"] = {
            "planner": cli_event["payload"].get("actuating_planner"),
            "ts": cli_event.get("ts"),
            "source": CLI_ALLOCATION_SOURCE,
        }
    else:
        data["configured_not_yet_in_effect"] = None

    journal_file = shadow_journal_path(fleet_dir(override=args.fleet_dir))
    journal_found = journal_file.exists()
    data["journal"] = {"path": str(journal_file), "found": journal_found}

    if not journal_found:
        data["agreement_streak"] = None
        data["change_agreement_streak"] = None
        data["change_agreement_streak_by_action"] = None
        data["provisioning_action"] = None
        data["gate"] = None
        return CommandResult(ok=True, message="runners shadow-status complete", data=data)

    records = read_shadow_journal(journal_file)

    def _trailing_streak(recs: list[dict[str, Any]]) -> int:
        streak = 0
        for rec in reversed(recs):
            if not rec.get("agreed"):
                break
            streak += 1
        return streak

    data["agreement_streak"] = {"streak": _trailing_streak(records), "total": len(records)}

    changed_records = [rec for rec in records if (rec.get("live_plan") or {}).get("changes")]
    data["change_agreement_streak"] = {
        "streak": _trailing_streak(changed_records),
        "total": len(changed_records),
    }

    def _change_action_tuples(rec: Mapping[str, Any]) -> set[tuple[str, str, str]]:
        live = (rec.get("live_plan") or {}).get("changes") or []
        shadow = (rec.get("shadow_plan") or {}).get("changes") or []
        live_set = {(c["repo"], c["runner"], c["action"]) for c in live}
        shadow_set = {(c["repo"], c["runner"], c["action"]) for c in shadow}
        return live_set & shadow_set

    def _action_counts(recs: Iterable[Mapping[str, Any]]) -> dict[str, int]:
        counts: dict[str, int] = {}
        for rec in recs:
            for _repo, _runner, action in _change_action_tuples(rec):
                counts[action] = counts.get(action, 0) + 1
        return counts

    trailing_changed_records: list[Mapping[str, Any]] = []
    for rec in reversed(changed_records):
        if not rec.get("agreed"):
            break
        trailing_changed_records.append(rec)

    total_action_counts = _action_counts(changed_records)
    streak_action_counts = _action_counts(reversed(trailing_changed_records))

    known_actions = {SlotAction.PARK.value, SlotAction.START.value}
    observed_actions = set(total_action_counts) | set(streak_action_counts)
    all_actions = known_actions | observed_actions

    data["change_agreement_streak_by_action"] = {
        action: {
            "streak": streak_action_counts.get(action, 0),
            "total": total_action_counts.get(action, 0),
        }
        for action in sorted(all_actions)
    }
    data["provisioning_action"] = SlotAction.START.value

    verdict = evaluate_shadow_gate(records)
    data["gate"] = {
        "ok": verdict.ok,
        "streak": verdict.streak,
        "streak_required": REQUIRED_STREAK,
        "streak_ok": verdict.streak_ok,
        "calendar_days": verdict.calendar_days,
        "calendar_days_required": REQUIRED_CALENDAR_DAYS,
        "days_ok": verdict.days_ok,
        "classes_covered": sorted(verdict.classes_covered),
        "classes_missing": sorted(verdict.classes_missing),
        "classes_ok": verdict.classes_ok,
        "unadjudicated": list(verdict.unadjudicated),
        "adjudication_ok": verdict.adjudication_ok,
        "report": verdict.report(),
    }

    return CommandResult(ok=True, message="runners shadow-status complete", data=data)


def render_runners_shadow_status(result: CommandResult) -> None:
    events_db = result.data.get("events_db", {})
    if not events_db.get("found"):
        print(f"  events.db: not found: {events_db.get('path')}")
    else:
        actuating = result.data.get("actuating")
        if actuating is None:
            print("  Actuating (source=prologue): no runner_allocation event found")
        else:
            print(
                f"  Actuating (source=prologue, authoritative): "
                f"{actuating.get('planner')} as of {actuating.get('ts')}"
            )
        configured = result.data.get("configured_not_yet_in_effect")
        if configured is not None:
            print(
                f"  CONFIGURED, NOT YET IN EFFECT (source=cli, newer): "
                f"{configured.get('planner')} as of {configured.get('ts')}"
            )

    journal = result.data.get("journal", {})
    if not journal.get("found"):
        print(f"  journal: not found: {journal.get('path')}")
    else:
        print(f"  Journal: {journal.get('path')}")
        all_streak = result.data.get("agreement_streak") or {}
        change_streak = result.data.get("change_agreement_streak") or {}
        print(
            f"    Agreement streak (all passes):                     "
            f"{all_streak.get('streak')}/{all_streak.get('total')}"
        )
        print(
            f"    Agreement streak (passes with a real change) "
            f"[LOAD-BEARING]: {change_streak.get('streak')}/{change_streak.get('total')}"
        )
        by_action = result.data.get("change_agreement_streak_by_action") or {}
        provisioning_action = result.data.get("provisioning_action") or "start"
        for action, info in sorted(by_action.items()):
            streak = info.get("streak", 0)
            total = info.get("total", 0)
            if total == 0:
                if action == provisioning_action:
                    note = " <- provisioning path, never compared"
                else:
                    note = " <- never compared"
            else:
                note = ""
            print(f"      {action}: {streak}/{total}{note}")
        gate = result.data.get("gate") or {}
        if gate:
            print(f"  Gate ok={gate.get('ok')} (section 6.3 -- ci_fleet.shadow_gate.evaluate):")
            for line in gate.get("report", "").splitlines():
                print(f"    {line}")
            print(
                "    Note: criterion 1a's streak counts "
                f"{all_streak.get('total')} pass(es), of which "
                f"{(all_streak.get('total') or 0) - (change_streak.get('total') or 0)} "
                "emitted no change; the change-emitting path has been "
                f"compared {change_streak.get('total')} time(s). "
                "Per-action counts are individual changes, not passes."
            )
