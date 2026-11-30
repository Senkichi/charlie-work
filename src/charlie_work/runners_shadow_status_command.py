"""``charlie runners shadow-status`` (issue #909): the ci_fleet shadow-planner report.

The parser registration, handler, and human-readable rendering for
``charlie runners shadow-status``, moved out of ``cli.py`` (issue #3248) under
the same ``*_command`` convention as ``register_junit_recorded_check_subparser``
et al.: ``cli.py`` keeps a one-line call to
``register_runners_shadow_status_subparser`` inside ``build_parser``, imports
``run_runners_shadow_status`` for its dispatch table, and calls
``render_runners_shadow_status`` from ``main`` after printing
``result.message``.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
from typing import Any

from ci_fleet.charlie_work_adapter import (
    CLI_ALLOCATION_SOURCE,
    UNATTENDED_ALLOCATION_SOURCE,
)

# NOTE: ci_fleet's shadow/rollback cluster (diff_journal, shadow_gate) is
# deliberately NOT imported here. Those modules exist only to serve
# `charlie runners shadow-status`, and ci_fleet is retiring them as the
# legacy-planner rollback path closes. Imported at module scope, the deletion
# of any one of them takes down the entire CLI -- including
# `charlie runners allocate` and `fleet supervise`, whose entry points import
# cli.py, which imports this module at module scope to wire the parser. That
# is not hypothetical: it happened on main (issue #929), and CI cannot see it,
# because ci_fleet is an editable path dependency whose working tree is live
# here while CI resolves the committed tree.
#
# They are imported inside run_runners_shadow_status instead, so a retired
# module breaks exactly the one read-only command that reports on it.
# There is no rule against a direct ci_fleet import (only against ci_fleet
# importing back out through the adapter -- see that module's docstring on
# the one-way boundary); the confinement here is about blast radius, not
# layering. The adapter surface itself (the two source constants above) is
# safe at module scope.
from .command_result import CommandResult
from .fleet_paths import fleet_dir
from .instrumentation import query_events


def register_runners_shadow_status_subparser(
    runners_sub: argparse._SubParsersAction,
) -> None:
    """Register the ``runners shadow-status`` subcommand on ``runners_sub``.

    Called by ``cli.build_parser`` at the position the inline registration
    occupied before the move (issue #3248), between ``status`` and
    ``ensure-started``, so ``--help`` ordering is unchanged.
    """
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
    """Report the ci_fleet shadow-planner rollback state (issue #909).

    Read-only. Reads two stores that live in two different directories and
    resolves both itself so neither is an operator input -- the "obvious"
    inference that the events DB lives beside the journal is wrong and fails
    silently (issue #909, trap 1):

    - ``events.db`` (this repo's state dir, ``<repo>/.var/charlie-work/``):
      ``runner_allocation`` events. ``source`` and ``actuating_planner`` live
      inside the JSON ``payload`` column, not as SQL columns, so they are read
      back out of the parsed dicts ``query_events`` already returns rather
      than pushed into a ``json_extract`` WHERE clause.
    - ``shadow-planner-diff.jsonl`` (the global fleet dir, ``fleet_dir()``):
      the shadow-vs-live diff journal.

    ``source='prologue'`` (the supervisor) is the only row that reflects what
    is actually actuating. The supervisor loads config once at startup and
    reuses the same object every loop iteration (see
    ``runner_allocation_pass.py``'s "the single flip point" comment), so after
    a config flip there can be a newer ``source='cli'`` row naming the *new*
    planner while the supervisor is still actuating the *old* one until it is
    replaced. That makes the filter load-bearing, not decorative (issue #909,
    trap 2): this command has no flag to drop it, and surfaces a newer
    ``cli`` row separately, explicitly labelled "configured, not yet in
    effect" rather than folding it into "actuating" where it would read as
    confirmation.

    The journal itself is NOT filtered by ``source`` -- unlike the events-db
    rows, ``source`` was added to :class:`ci_fleet.diff_journal.DiffRecord`
    recently and is ``None`` on the large majority of existing records
    (verified 2026-08-04: 1024/1041 have no ``source`` at all). Filtering the
    journal by it would silently drop nearly the whole corpus.

    Two agreement streaks are reported, not one, because the obvious single
    number is hollow: the fleet is idle almost every pass, so a streak over
    *all* passes is dominated by two planners agreeing to do nothing.
    Verified 2026-08-04: of 1041 journal records, only 1 has a non-empty
    ``live_plan["changes"]`` (a single park action) -- the change-emitting
    path has been compared exactly once, even though the all-passes streak is
    over a thousand. Reporting only the all-passes number would let an
    operator read "agreed 1040 times" as "the acting path is thoroughly
    validated," which it is not. The change-restricted streak is the
    load-bearing one and is labelled as such in both the data and the
    rendered output.

    The gate verdict (``ci_fleet.shadow_gate.evaluate``) is real §6.3
    production logic, not reimplemented here -- its ``streak``/``total`` match
    this command's "all passes" figures exactly, since both walk the same
    journal the same way. Per the issue's closing note: ``ok: True`` here
    licenses "agreed N consecutive times" and nothing stronger. In
    particular ``adjudication_ok`` is true *vacuously* whenever there have
    been zero disagreements to adjudicate -- it does not mean the adjudication
    path has ever been exercised, and this command does not claim it does.
    """
    # Imported here, not at module scope, on purpose -- see the note by the
    # ci_fleet imports at the top of this file. This command is the only
    # consumer of ci_fleet's shadow/rollback cluster, and that cluster is
    # being retired; confining the import confines the failure to this
    # command instead of taking down every other `charlie` subcommand.
    # Deliberately NOT wrapped in try/except ImportError: a retired module
    # should fail loudly here, where the traceback names the missing module,
    # rather than being bound to None and surfacing later as an
    # AttributeError with the cause erased.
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

    # Function-local too, for a different reason than the ci_fleet imports
    # above: ``cli`` imports this module to wire its parser, so a module-level
    # ``from .cli import bootstrap_command`` would be circular (issue #3248).
    from .cli import bootstrap_command

    ctx = bootstrap_command(args)

    data: dict[str, Any] = {}

    # --- Store 1: events.db (this repo's state dir) -----------------------
    # Same location instrumentation.py's _db_path derives: state.json's
    # parent, i.e. paths.root. Checked for existence before doing anything
    # else so a missing DB is reported as missing rather than silently
    # created -- sqlite3.connect() would otherwise create an empty file the
    # instant query_events() opened it, which is not a "read-only reporter"
    # for a store that was never written.
    events_db_path = ctx.paths.root / "events.db"
    events_db_found = events_db_path.exists()
    data["events_db"] = {"path": str(events_db_path), "found": events_db_found}

    prologue_event: dict[str, Any] | None = None
    cli_event: dict[str, Any] | None = None
    # True when the cli row is more recent than the prologue row (or there is
    # no prologue row at all). Decided structurally from insertion order
    # (query_events' id-ascending ordering, reversed below to scan newest
    # first) rather than by comparing the ``ts`` strings: wall-clock time is
    # exactly the kind of signal that can go backwards (NTP step, DST, a
    # rebooted host with a wrong clock), and this comparison is the one
    # trap-2 depends on to keep a dry-run pre-check from reading as
    # confirmation -- it must not be the one field allowed to lie.
    cli_newer_than_prologue = False
    if events_db_found:
        # kind is the only indexed column this query needs; source and
        # actuating_planner are read back out of the parsed payload dict
        # query_events() already returns, per trap 1 above. No limit: the
        # live corpus is ~2000 runner_allocation rows, trivial to scan, and a
        # limit risks missing the latest prologue row behind a burst of cli
        # rows within the window.
        allocation_events = query_events(ctx.paths.state_file, kind="runner_allocation")
        for event in reversed(allocation_events):  # most recent (highest id) first
            source = event.get("payload", {}).get("source")
            if source == UNATTENDED_ALLOCATION_SOURCE and prologue_event is None:
                prologue_event = event
            elif source == CLI_ALLOCATION_SOURCE and cli_event is None:
                cli_event = event
                # If no prologue row has been seen yet while scanning newest
                # first, none exists more recent than this cli row.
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

    # The cli row is surfaced only when it is more recent than the prologue
    # row -- an *older* cli row is just a historical pre-check, not a
    # pending, not-yet-actuated change. Trap 2: this check, and the fact that
    # "actuating" above is keyed on source='prologue' alone, is the entire
    # reason a dry-run pre-check cannot be misread as confirmation.
    if cli_event is not None and cli_newer_than_prologue:
        data["configured_not_yet_in_effect"] = {
            "planner": cli_event["payload"].get("actuating_planner"),
            "ts": cli_event.get("ts"),
            "source": CLI_ALLOCATION_SOURCE,
        }
    else:
        data["configured_not_yet_in_effect"] = None

    # --- Store 2: shadow-planner-diff.jsonl (global fleet dir) -------------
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

    # The load-bearing figure (see docstring): restricted to passes whose
    # live plan actually emitted a change, i.e. non-empty
    # live_plan["changes"]. live_plan is a dict, not a list -- len(live_plan)
    # counts its keys ('budget', 'budget_reason', 'changes', 'notes',
    # 'targets') and is always non-zero, which silently reports every no-op
    # pass as a "real" one. The list to check is live_plan["changes"].
    changed_records = [rec for rec in records if (rec.get("live_plan") or {}).get("changes")]
    data["change_agreement_streak"] = {
        "streak": _trailing_streak(changed_records),
        "total": len(changed_records),
    }

    # Per-action split of the load-bearing streak (#926). Counts individual
    # changes, not passes, because one pass can contain several decisions. The
    # action for a change is taken only where both planners agree on the exact
    # (repo, runner, action) tuple -- a disagreement about the kind of change
    # is the finding and must not be collapsed into a bucket.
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

    # The trailing run of changed passes that all agreed (same suffix that
    # underlies change_agreement_streak, but we need the records, not just a
    # count, to tally the actions inside them).
    trailing_changed_records: list[Mapping[str, Any]] = []
    for rec in reversed(changed_records):
        if not rec.get("agreed"):
            break
        trailing_changed_records.append(rec)

    total_action_counts = _action_counts(changed_records)
    streak_action_counts = _action_counts(reversed(trailing_changed_records))

    # Always show both SlotAction values so a 0/0 action is surfaced even when
    # it has never been observed in the journal.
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
    """Print the ``runners shadow-status`` report for a successful result.

    The print block ``main`` ran inline before the move (issue #3248), called
    under the same condition (``args.runners_command == "shadow-status" and
    result.ok``). ``main`` keeps printing ``result.message`` first, as it does
    for every ``runners`` command.
    """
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
            # The gate's own streak/total (criterion 1a) is the
            # all-passes figure above, restated -- printed last here so
            # it lands as the final word instead of "GATE OPEN". Numbers
            # only, no editorializing: an operator who reads only the
            # gate report otherwise ends on an unqualified pass that
            # buries exactly the gap the load-bearing streak exists to
            # surface (a change-emitting comparison count of
            # change_streak.total, not all_streak.total).
            print(
                "    Note: criterion 1a's streak counts "
                f"{all_streak.get('total')} pass(es), of which "
                f"{(all_streak.get('total') or 0) - (change_streak.get('total') or 0)} "
                "emitted no change; the change-emitting path has been "
                f"compared {change_streak.get('total')} time(s). "
                "Per-action counts are individual changes, not passes."
            )
