from __future__ import annotations

from typing import Any

DEFAULT_MIN_PRS_PER_ARM = 100
EQUIVALENCE_MULTIPLE = 2
EQUIVALENCE_MARGIN = 0.05
MIN_EQUIVALENCE_EVENTS_PER_ARM = 1


def evaluate_stopping_rule(
    arms: list[str],
    prs_assigned: dict[str, int],
    outcome_metric: dict[str, Any] | None,
    min_prs_per_arm: int,
    z: float,
) -> dict[str, Any]:
    equivalence_min = EQUIVALENCE_MULTIPLE * min_prs_per_arm
    rule: dict[str, Any] = {
        "min_prs_per_arm": min_prs_per_arm,
        "equivalence_min_prs_per_arm": equivalence_min,
        "equivalence_margin": EQUIVALENCE_MARGIN,
        "min_equivalence_events_per_arm": MIN_EQUIVALENCE_EVENTS_PER_ARM,
        "outcome_metric": outcome_metric["name"] if outcome_metric else None,
        "confidence_z": z,
        "post_experiment_config": "reviewer.effort_experiment_fraction: 0.0",
        "met": False,
        "verdict": "not_met",
        "detail": "",
    }
    if len(arms) < 2:
        rule["detail"] = f"fewer than two arms observed ({len(arms)}); nothing to compare"
        return rule
    if outcome_metric is None:
        rule["detail"] = (
            "no outcome metric is derivable from the recorded event stream; "
            "the experiment cannot end on activity metrics alone"
        )
        return rule
    short = {a: n for a, n in prs_assigned.items() if n < min_prs_per_arm}
    if short:
        detail = ", ".join(f'arm "{a}" has {n} assigned PRs' for a, n in sorted(short.items()))
        rule["detail"] = f"minimum {min_prs_per_arm} assigned PRs per arm not reached: {detail}"
        return rule
    per_arm_entries = outcome_metric.get("per_arm") or {}
    observed = outcome_metric.get("observed_events_per_arm") or {}
    events_per_arm: dict[str, int] = {}
    for a in arms:
        k = observed.get(a)
        if not isinstance(k, int) or isinstance(k, bool):
            k = (per_arm_entries.get(a) or {}).get("k")
        events_per_arm[a] = k if isinstance(k, int) and not isinstance(k, bool) else 0
    rule["outcome_events_per_arm"] = events_per_arm
    counts = ", ".join(f"{a}={events_per_arm[a]}" for a in arms)
    decided = [
        d
        for d in outcome_metric["differences"]
        if d["ci95"] and (d["ci95"][0] > 0 or d["ci95"][1] < 0)
    ]
    if decided:
        best = decided[0]
        a, b = best["pair"]
        better = b if best["diff"] > 0 else a
        worse = a if best["diff"] > 0 else b
        rule.update(
            met=True,
            verdict="difference_detected",
            detail=(
                f'{outcome_metric["name"]} differs: arm "{better}" is lower '
                f"(pair {a} vs {b}, diff {best['diff']:+.4f}, "
                f"95% CI [{best['ci95'][0]:+.4f}, {best['ci95'][1]:+.4f}]). "
                f'Adopt arm "{better}" (lower post-approval defect rate over '
                f'arm "{worse}") and set reviewer.effort_experiment_fraction: 0.0.'
            ),
        )
        return rule
    starved = sorted(a for a, k in events_per_arm.items() if k < MIN_EQUIVALENCE_EVENTS_PER_ARM)
    if starved:
        named = ", ".join(f'"{a}"' for a in starved)
        rule["detail"] = (
            f"zero outcome events were observed for arm(s) {named} "
            f"(observed outcome events per arm: {counts}); the rule is "
            "underpowered and cannot conclude until every arm observes at "
            f"least {MIN_EQUIVALENCE_EVENTS_PER_ARM} outcome event(s) -- "
            "an arm with zero observed outcome events cannot be told apart "
            "from a dead outcome channel, so this is a channel-liveness "
            "problem to investigate, not progress toward the equivalence "
            "bound."
        )
        return rule
    if not all(n >= equivalence_min for n in prs_assigned.values()):
        rule["detail"] = (
            "minimum per-arm N reached, but the outcome-metric difference "
            "intervals are not yet decisive and the equivalence bound "
            f"({equivalence_min} PRs/arm) is not reached (observed outcome "
            f"events per arm: {counts}) -- keep running."
        )
        return rule
    all_pairs_intervalled = bool(outcome_metric["differences"]) and all(
        d["ci95"] for d in outcome_metric["differences"]
    )
    within_margin = all_pairs_intervalled and all(
        d["ci95"][0] >= -EQUIVALENCE_MARGIN and d["ci95"][1] <= EQUIVALENCE_MARGIN
        for d in outcome_metric["differences"]
    )
    if within_margin:
        rule.update(
            met=True,
            verdict="no_detectable_difference",
            detail=(
                f"every arm has >= {equivalence_min} assigned PRs, every arm "
                f"observed >= {MIN_EQUIVALENCE_EVENTS_PER_ARM} outcome "
                f"event(s), and every {outcome_metric['name']} difference "
                f"interval lies inside the stated equivalence margin "
                f"(+/-{EQUIVALENCE_MARGIN:.2f}). End the experiment "
                "(effort_experiment_fraction: 0.0); pick the arm with the "
                "lower review_cost_per_pr_usd_mean."
            ),
        )
        return rule
    rule["detail"] = (
        f"equivalence bound ({equivalence_min} PRs/arm) reached, but the "
        f"{outcome_metric['name']} difference intervals are wider than the "
        f"stated equivalence margin (+/-{EQUIVALENCE_MARGIN:.2f}) without "
        "excluding 0 -- keep running."
    )
    return rule
