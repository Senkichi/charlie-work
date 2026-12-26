from __future__ import annotations

import statistics
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

try:
    from charlie_work.heartbeat_alarms import Finding, anomaly_finding, ok_finding, parse_iso
except ImportError:  # pragma: no cover - exercised by the file-path-load subprocess test
    import importlib.util as _ilu
    import sys as _sys

    _LEAF = "_cw_heartbeat_alarms"
    _mod = _sys.modules.get(_LEAF)
    if _mod is None:
        _spec = _ilu.spec_from_file_location(
            _LEAF, Path(__file__).with_name("heartbeat_alarms.py")
        )
        _mod = _ilu.module_from_spec(_spec)
        _sys.modules[_LEAF] = _mod
        _spec.loader.exec_module(_mod)
    Finding, anomaly_finding, ok_finding, parse_iso = (
        _mod.Finding,
        _mod.anomaly_finding,
        _mod.ok_finding,
        _mod.parse_iso,
    )

FOREMAN_TURN_SPIKE_MULTIPLIER = 3
FOREMAN_TURN_MEDIAN_WINDOW = 20
FOREMAN_PASS_STALE_MULTIPLIER = 2
FOREMAN_BREAKER_REASON = "breaker"


def eval_foreman_turn_tokens(
    name: str,
    turn_tokens: Sequence[int],
    spike_multiplier: int = FOREMAN_TURN_SPIKE_MULTIPLIER,
    window: int = FOREMAN_TURN_MEDIAN_WINDOW,
) -> Finding:
    check = f"foreman-turn-tokens {name}"
    if len(turn_tokens) < 2:
        return ok_finding(check, name, f"turns={len(turn_tokens)} (need 2+ for a trailing median)")
    prior = list(turn_tokens[-(window + 1) : -1])
    median = statistics.median(prior)
    latest = turn_tokens[-1]
    facts = f"latest={latest} median_last{len(prior)}={median} threshold={spike_multiplier}x"
    if median <= 0:
        return ok_finding(check, name, f"median is zero -- no baseline to spike against ({facts})")
    if latest > spike_multiplier * median:
        return Finding(
            check,
            name,
            "anomaly",
            f"Turn token spike: latest Turn used {latest} tokens, "
            f"> {spike_multiplier}x the trailing median {median} of the "
            f"foreman's last {len(prior)} Turns ({facts})",
            facts,
        )
    return ok_finding(check, name, facts)


def eval_foreman_turns_per_day(
    name: str,
    turns_today: int,
    turns_today_date: str,
    bound: int | None,
    now: datetime,
) -> Finding:
    check = f"foreman-turns-per-day {name}"
    today = now.astimezone(timezone.utc).strftime("%Y-%m-%d")
    facts = f"turns_today={turns_today} date={turns_today_date or 'unset'} bound={bound}"
    if turns_today_date != today:
        return ok_finding(check, name, f"counter is not today's ({facts})")
    if bound is None:
        return ok_finding(check, name, f"no charter bound to compare ({facts})")
    if turns_today >= bound:
        return Finding(
            check,
            name,
            "anomaly",
            f"max_turns_per_day reached: {turns_today} Turns today against "
            f"bound {bound} -- the foreman can take no further Turn until "
            f"tomorrow ({facts})",
            facts,
        )
    return ok_finding(check, name, facts)


def eval_foreman_breaker(name: str, degraded_reasons: Sequence[str]) -> Finding:
    check = f"foreman-breaker {name}"
    if FOREMAN_BREAKER_REASON in degraded_reasons:
        return Finding(
            check,
            name,
            "anomaly",
            f"escalation breaker tripped on foreman {name} -- degraded, new "
            "issues stay unarmed until the breaker's decision item is "
            "resolved or the rate falls back under the threshold "
            f"(degraded_reasons={sorted(degraded_reasons)})",
            f"degraded_reasons={sorted(degraded_reasons)}",
        )
    return ok_finding(check, name, f"degraded_reasons={sorted(degraded_reasons)}")


def eval_foreman_state(name: str, state: str, degraded_reasons: Sequence[str]) -> Finding:
    check = f"foreman-state {name}"
    if state == "faulted":
        return Finding(
            check,
            name,
            "anomaly",
            f"foreman {name} is faulted (3 consecutive failed Turns) -- "
            f"no further Turns until `charlie gang resume {name}`",
            f"state={state}",
        )
    if state == "degraded" and FOREMAN_BREAKER_REASON not in degraded_reasons:
        reasons = sorted(degraded_reasons) or ["unrecorded"]
        return Finding(
            check,
            name,
            "warn",
            f"foreman {name} is degraded ({', '.join(reasons)}) -- an open "
            f"decision item is past its max_unanswered_days bound; see "
            f"`charlie gang interventions {name}`",
            f"state={state} degraded_reasons={reasons}",
        )
    return ok_finding(check, name, f"state={state}")


def eval_foreman_pass_freshness(
    newest_ts: str | None,
    interval_minutes: float,
    now: datetime,
    stale_multiplier: float = FOREMAN_PASS_STALE_MULTIPLIER,
) -> Finding:
    check = "foreman-pass-freshness"
    stale_min = stale_multiplier * interval_minutes
    if newest_ts is None:
        return anomaly_finding(
            check,
            None,
            "no foreman_pass_completed event recorded -- foremen exist but "
            "the pass has never run (the supervise loop's `charlie scheme` "
            "spawn may be failing; see foreman_pass_start_failed events)",
        )
    newest_dt = parse_iso(newest_ts)
    if newest_dt is None:
        return anomaly_finding(
            check, None, f"newest foreman_pass_completed ts unparseable: {newest_ts!r}"
        )
    age_min = (now - newest_dt).total_seconds() / 60.0
    facts = f"newest_pass={newest_ts} age={round(age_min)}m interval={interval_minutes}m threshold={round(stale_min)}m"
    if age_min > stale_min:
        return Finding(
            check,
            None,
            "anomaly",
            f"no foreman pass in {round(age_min)}m (newest "
            f"foreman_pass_completed {newest_ts}), "
            f"threshold={round(stale_min)}m = {stale_multiplier}x "
            f"interval -- the supervise loop stopped spawning `charlie "
            f"scheme` ({facts})",
            facts,
        )
    return ok_finding(check, None, facts)
