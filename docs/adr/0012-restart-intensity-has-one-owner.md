# Restart intensity has one owner, and callers name their moment

Accepted 2026-12-17.

Restart intensity is bounded by several tallies: redispatches, no-op redispatches, paired worker deaths, blocked-environment launches, and foreign-writer reaps. The comparisons bounding them were scattered across the Rework dispatch pre-checks, the dead-worker sweep, the launch recorder, and the orphan no-PR lane. Two comparison operators were in use because the sites count at different moments: a pre-launch check judges an attempt that is not yet in the tally, while a post-stamp check judges a tally that already includes the attempt.

`src/charlie_work/restart_intensity.py` owns the cap rule. Every comparison that bounds Restart intensity goes through it. A caller names its moment instead of choosing an operator: `BEFORE_NEXT_ATTEMPT` compares `count >= cap` (implemented as `count + 1 > cap`), and `AFTER_THIS_ATTEMPT` compares `count > cap`.

A verdict carries the cap that tripped, its reason class, the count as the caller counted it, and an optional remedy. It carries no reason string. Escalation reasons stay literal at each escalation site, chosen there from the verdict's cap, so the escalation-reason guard can continue to resolve them.

The two stall-tally precedence orders are kept rather than unified. Before the next attempt the no-op tally is tested first, matching the Rework dispatch pre-checks. After this attempt the paired death count is tested first, matching the dead-worker sweep restore. The orders are observable when both tallies are over the cap.

Amended 2026-12-25 by issue #3595: the two stall tallies now use one precedence order at both moments. The paired death count is tested first, then the no-op tally; the single order is observable when both tallies are over the cap.

The throttle re-arm budget in `dead_worker_sweep/decide_reap.py` reuses the `max_auto_redispatch` configuration knob, but it is not Restart intensity and does not route through this module.

## Considered Options

- **Leave the comparisons inline.** Rejected. The same rule already existed at several sites, and the Rework classifier would have to copy it again. A later change to the rule could then update one copy and miss another.
- **Force one comparison operator everywhere.** Rejected. It would change verdicts: the pre-launch sites deliberately include the attempt they are considering, while the post-stamp sites already include it in their histories.
- **Move the windowed-history readers into the owner module.** Rejected for this step. `restart_intensity` imports those readers; moving them would widen a no-behaviour-change relocation into a second migration.

## Consequences

- A new Restart-intensity comparison must name a `Moment`; it cannot introduce a local `>` or `>=` reading without bypassing the owner module.
- The observable precedence difference between the dispatch pre-checks and the sweep restore is preserved deliberately, not treated as accidental drift.
- Escalation reason strings remain at their escalation sites and keep their existing literal form.
- `dead_worker_sweep/decide_reap.py` continues to use `max_auto_redispatch` as a throttle re-arm budget outside this contract.
