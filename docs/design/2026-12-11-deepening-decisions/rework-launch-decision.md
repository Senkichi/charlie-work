# Open decisions: Rework launch decision

Part of the [decision register](README.md). Design: [`../2026-12-11-deepening-rework-launch-decision.md`](../2026-12-11-deepening-rework-launch-decision.md).

Status on 2026-12-11: the Operator approved the recommendation on every entry in this file, so each "Recommendation" line is the decision. The defect issues for the entries listed in section 2 of the README are filed. The text below is as written at review time, so a mention of a drafted issue means the issue now named on the entry's Unblocks line.

The design (`docs/design/2026-12-11-deepening-rework-launch-decision.md`) puts the per-PR (pull request) Rework classification, today written twice as a dry-run loop and a live loop in `_dispatch_rework_impl`, behind one pure function, turns the mid-classification foreign-writer reap and Salvage into remedy requests, and gives every Restart intensity cap comparison (15 sites in six files) one owner module, `restart_intensity`. It runs as migration steps 0 to 11, all behaviour-neutral except step 10 (the fresh dispatch dry-run). Sixteen decisions follow: the doc's 13 open questions (RLD-Q1 to RLD-Q13) and 3 added ones (RLD-A1 to RLD-A3). No RLD-D entries are needed: the two drafted issues that wait on an operator choice wait on RLD-Q2 and RLD-Q8.

### RLD-Q1. Allow the collect-gate exemption to retire 13 tests
**Decide:** Will you apply the `collect-gate-exempt` Escape hatch label so step 6 can delete 13 end-to-end Rework tests that the new table rows restate, or must they all stay?

**Today:** The collect-only gate fails a PR that removes a test leaf unless the leaf reappears in a sibling module or you apply the label (`src/charlie_work/collect_only_gate.py:86-105`, `docs/RUNBOOK.md:255-284`). Step 6 would retire four dry-run mirrors, five head and patch-identity routing cases and four cap-arithmetic cases; two of the cap cases are the only end-to-end pins of the Escalation write.

**Options:** (a) apply the label and land step 6: 13 fewer slow tests, live wiring covered only by the parity file and kept tests; (b) decline and skip step 6: duplicate coverage and slower runs stay; (c) label only the four dry-run mirrors once the step 1 parity file covers each through `app.dispatch_rework()`: small saving, live-path tests kept.

**Recommendation:** (b) Decline this round and skip step 6; revisit only the four dry-run mirrors after steps 4 and 5 run green, and only if the parity file covers each mirror row. Confidence: high.

**Why:** The 13 tests are exactly the wiring checks that table rows at the new interface cannot replace, and the design's own risk is orderings a table does not express. Nothing else in steps 0 to 11 depends on step 6. The cost is a round that adds tests and removes none, plus the CI (continuous integration) time of three test files.

**Best case against:** The partial option is cheap and auditable: the four dry-run mirrors only assert planning buckets that the parity file asserts too, and the gate still prints every waived finding (`docs/RUNBOOK.md:268-271`).

**Gates:** Step 6 only.

**If wrong:** Step 6 can land later in one PR with the label, so waiting loses nothing; removing tests wrongly is the harder mistake to notice.

**Only you know:** Whether CI time on these three test files is a real pain point; if it is, (c) becomes attractive.

### RLD-Q2. Stop the sweep restore double-stamping redispatch_at
**Decide:** A Rework launch and the sweep's restore of that same dead Worker each append a `redispatch_at` stamp, so one pure death reads as a no-op. Keep that, or count each launch-and-death cycle once after the refactor?

**Today:** The launch-success block stamps and persists (`src/charlie_work/orchestration/state_dispatch_rework.py:1422-1427`, `:1456`); the restore adds a second stamp (`src/charlie_work/dead_worker_sweep/effects_rework.py:258-264`, persisted `:373`), deliberately per the issue 315 comment at `:254-256`. Existing tests already pin the double stamp (`tests/test_charlie_work_classify_dead_rework.py:394`, `:504`), and the fix makes four existing tests fail until re-seeded. At cap 3 a pure death loop escalates as `redispatch_cap_exceeded` at the third launch (`:1427`, 5 > 3) with a live Worker and never tries the `worker_death_loop` Salvage remedy (`:621-635`).

**Options:** (a) preserve permanently: death loops keep escalating early under the "worker is spinning" reason; (b) preserve through the refactor, then a separate behaviour-change issue drops the restore stamp and rewrites the pinned tests; (c) change it inside the refactor: breaks the behaviour-neutral rule.

**Recommendation:** (b) Pin it in step 2, then file the fix: the restore stops appending and compares the persisted history that already holds the launch stamp, keeps the `entry['redispatch_at']` assignment so the writer guard holds, rewrites `tests/test_charlie_work_classify_dead_rework.py:394` and `:504` with one-stamp-per-cycle seeds, and re-checks `tests/test_rework_throttle_exemption.py:415-430`. Confidence: medium.

**Why:** Later contracts treat the launch stamp as the one attempt record (`src/charlie_work/rework_attempt_exemption.py:1-21`, the issue 2282 refund), and the orphan sweep credits a death without stamping, so the restore is the outlier. One stamp per cycle reaches the death-loop check first, which tries Salvage and gives the right triage text. The cost is up to one more paid Worker session per death loop and four rewritten tests.

**Best case against:** The restore stamp was added on purpose (issue 315 finding 2, so the cap "is actually consulted") and existing tests pin it as intended; this amended the first recommendation to name those test rewrites explicitly.

**Gates:** No refactor step waits on it; the fix lands after step 2 and before step 7, or after step 7 as a change to the history passed to `judge_stall`.

**If wrong:** Extra Worker sessions on death loops; reverting is restoring one append.

**Only you know:** Whether `watchdog.max_auto_redispatch` on your host was tuned with the double count in mind; if it was raised to compensate, lower it when the fix lands.

**Unblocks:** `rework-restore-double-stamps-redispatch` (filed as issue 3357).

### RLD-Q3. Order of no-op and death-loop cap checks
**Decide:** When both the no-op tally and the paired death tally are over the cap, dispatch reports `redispatch_cap_exceeded` and the sweep reports `worker_death_loop`. Keep both orders, or unify later?

**Today:** Dispatch tests no-op first (`state_dispatch_rework.py:610`, then `:615-619`); the sweep tests the death loop first (`effects_rework.py:303-314`). The reason decides what a mechanical de-escalation resets: `worker_death_loop` pops only `worker_death_at` (`src/charlie_work/unescalate_reset_fields.py:463`), so the next unchanged-head pre-check re-escalates as `redispatch_cap_exceeded`. Only the dispatch death-loop branch tries Salvage (`:621-635`).

**Options:** (a) pin both orders inside `restart_intensity`: no behaviour change; (b) later unify on death-loop first: dispatch tries Salvage before escalating; (c) later unify on no-op first: the resulting auto-clear resets `redispatch_at` and so both tallies.

**Recommendation:** (a) Pin both orders this round. Do not unify until the `worker_death_loop` reset also pops `redispatch_at` (add it to the tuple at `unescalate_reset_fields.py:463`); after that, unify on death-loop first. Confidence: medium.

**Why:** Unifying silently would change which field an auto-clear resets. Death-loop first is the better long-term order because it reaches Salvage, but only once its auto-clear resets both lists, otherwise clears are inert and burn `auto_deescalation_count`. The cost is keeping a per-moment branch inside `judge_stall`.

**Best case against:** Unifying on death-loop first now, together with the reset fix in one issue, would remove that branch before step 7 freezes it; pinning keeps a known-worse order that skips Salvage exactly when stranded work is likeliest.

**Gates:** Shapes steps 2, 3 and 7; work can start now.

**If wrong:** Pinning costs one branch; a wrong unification creates noisy but reversible inert auto-clears.

### RLD-Q4. Windowed death tally in the sweep restore
**Decide:** Should the sweep's restore compare windowed Worker deaths, as dispatch does, and should the throttle arm stop writing its windowed death list back to the State cache?

**Today:** The restore credits through `_credit_worker_death`, which returns the raw, unwindowed history plus this death (`src/charlie_work/dispatch_selection.py:437`), and compares it with a windowed `redispatch_at` (`effects_rework.py:258`, `:284-314`); the paired count is min(raw deaths, windowed redispatches), so old deaths can trip `worker_death_loop` after one in-window death and suppress the no-op cap. Dispatch windows both lists and honours the no-op checkpoint (`dispatch_selection.py:353-378`). On a provider-throttle death the restore writes the windowed list back (`effects_rework.py:287`, `:374-375`), deleting older deaths. Both were reproduced with failing tests.

**Options:** (a) keep raw: old deaths keep inflating the death tally; (b) compare windowed, persist raw: matches dispatch and the issue 1784 "window at read time only" rule; (c) (b) plus stop the throttle-arm write in the same PR: one consistent raw-persist, windowed-compare split; (d) (b) and a separate issue for the throttle-arm write.

**Recommendation:** (c) Fix both in one behaviour-change PR after step 2: compare `_windowed_worker_death_at` over the credited raw list, persist the raw list, and assign `worker_death_at` only when a death was credited. Keep today's behaviour through the refactor. Confidence: medium.

**Why:** No restore test seeds out-of-window deaths or a checkpoint, so no pin breaks, and the credit helper's own docstring says only read-time accessors bound a cap check. Fixing one without the other leaves either a wrong tally or a truncating write. The cost is that caps trip later on issues with a no-op checkpoint.

**Best case against:** The throttle-arm truncation matters little on its own, because every writer already persists `redispatch_at` windowed and the min() clamps any revived deaths; this amended the first recommendation from two issues to one PR.

**Gates:** Independent of the refactor; land after step 2 and before step 7, or after step 7 by changing the history the caller builds.

**If wrong:** Death loops escalate slightly later; reverting is one call.

**Unblocks:** issue drafts `restore-counts-raw-deaths-outside-window` (filed as issue 3358), `throttle-restore-truncates-death-history` (filed as issue 3358) (file or land them as one PR).

### RLD-Q5. Throttle death escalating at the no-open-PR reclaim
**Decide:** At the no-open-PR reclaim, a provider-throttle death skips the stamp but still escalates when stored history is already over the cap. Keep that, or make a throttle death never the one that escalates there?

**Today:** `redispatch_verdict` sets `escalate = cls.immediate or len(redispatch_at) > max_auto_redispatch` regardless of throttle (`src/charlie_work/dead_worker_sweep/decide_dead_sessions.py:172-175`; one caller, `decide_dead_sessions_plan.py:232`). The restore, the pre-review route (`effects_rework.py:303-314`, `:619-621`) and the orphan redispatch lane, even at cap 0 (`tests/test_harness_auth_failure.py:313-325`), never escalate on a throttle death. No test covers the over-cap throttle case.

**Options:** (a) keep: a throttle wave on an over-cap issue escalates at once; (b) change: escalate only on `cls.immediate` or on a non-throttle death over the cap, matching the other lanes.

**Recommendation:** (b) Change it in a small separate issue after step 3 (step 3 stays neutral with `throttle_exempt=False`), adding the over-cap throttle row to `tests/test_dws_dead_sessions_decision.py`. Confidence: high.

**Why:** The issue 1993 rule that a throttle death never escalates is enforced everywhere else, and not escalating does not fail open: the issue is relabelled after the cooldown and the next ordinary death still escalates. Over-cap history here can come from a lowered cap or earlier Rework-lane stamps in the window. The cost is one boolean in a pure function and one test row.

**Best case against:** The case is rare, and an operator might prefer a throttle wave on an already over-cap issue to escalate quickly rather than cycle once more.

**Gates:** No refactor step waits; after step 3 it is a change to the `throttle_exempt` argument of `judge_redispatch`.

**If wrong:** One extra relabel cycle on a throttled over-cap issue; trivial to revert.

### RLD-Q6. Persisting the pre-review route's comparison stamp
**Decide:** The pre-review route adds a stamp for its cap comparison but persists it only when it escalates. Keep that?

**Today:** `effects_rework.py:602-621` compares `redispatch_at` plus a stamp and writes that list only into the Escalation's `issue_extra` (`:633`); the non-escalating path leaves `redispatch_at` untouched (`:664-671`), and the next Rework launch stamps it (`state_dispatch_rework.py:1422-1456`).

**Options:** (a) keep not persisting, and model the site in `restart_intensity` as a before-next-attempt comparison over the unpersisted history: each cycle counts once; (b) persist: the route joins the RLD-Q2 double count.

**Recommendation:** (a) Keep it, model it as the BEFORE moment, and keep building the stamped list only for the Escalation's `issue_extra` so on-disk output is unchanged. Confidence: high.

**Why:** `len(history + [stamp]) > cap` equals `len(history) >= cap`, so the BEFORE naming changes no verdict and drops the phantom stamp from the comparison. Persisting would reintroduce the RLD-Q2 defect on this route. The cost is nothing in behaviour.

**Best case against:** The Escalation path still persists the phantom stamp, so on-disk history differs between escalating and not escalating, and the stamped list survives in the write path anyway.

**Gates:** Shapes step 7 only.

**If wrong:** No behaviour cost; the naming is internal and reversible.

### RLD-Q7. Clock source for Restart intensity windows
**Decide:** Keep reading window starts from the wall clock, or move them to the Host port clock in a named step?

**Today:** Window starts read `datetime.now(UTC)` (`src/charlie_work/no_op_checkpoint.py:62`), most stamps come from the Host port clock (`state_dispatch_rework.py:1423`, `effects_rework.py:263`), and the death credit stamps from the wall clock (`dispatch_selection.py:432`). In production `RealClock.now()` is the wall clock (`src/charlie_work/host/clock.py:24-26`), so the two agree.

**Options:** (a) keep the wall clock: no production effect; (b) move to the Host port clock: deterministic tests, but every test seeding wall-clock-relative stamps needs an audit.

**Recommendation:** (a) Keep the wall clock this round and do not schedule the move; if done later, make it its own issue after step 11 and audit FakeClock-using cap tests for empty windows first. Confidence: high.

**Why:** The only benefit is test determinism, and the cost is a wide test audit in a round whose risk is already concentrated in ordering. The cost of deferring is a latent test hazard that stays open.

**Best case against:** A test that installs a FakeClock at a past time (`tests/conftest.py:703-719` allows it) writes stamps outside the wall-clock window, so its cap checks could pass vacuously; no such test was found.

**Gates:** None.

**If wrong:** No production cost; deferring only delays test determinism.

### RLD-Q8. Meaning of max_auto_redispatch set to zero
**Decide:** With `watchdog.max_auto_redispatch: 0`, every Rework candidate escalates before launch as `dispatch_blocked_environment` although no block was recorded. What should zero mean for the Rework lane?

**Today:** The blocked-environment pre-check uses `len(prior_blocked) >= cap` at `state_dispatch_rework.py:489` (live) and `:277` (dry-run), so 0 >= 0 trips on an empty list; the config comment calls 0 "never redispatch" (`src/charlie_work/config.py:2160-2161`) and there is no lower bound (`:2091`). Guarding that pre-check alone does not give zero a clean meaning: an unchanged-head candidate then escalates at the no-op pre-check (`:610`, 0 >= 0) as `redispatch_cap_exceeded`, and a head-moved one launches a paid Worker and escalates at `:1427` (1 > 0) while it is live. At least four tests use cap 0 as a reachability fixture, and `tests/test_charlie_work_dispatch_rework_worktree.py:414-428` calls the `>=` versus `>` split deliberate.

**Options:** (a) keep the behaviour and document in RUNBOOK that 0 disables automatic Rework launches: no code change, the misleading reason stays; (b) guard the pre-check so an empty tally never trips (the drafted Change): swaps one misleading reason for another and adds a paid launch on one route; (c) give cap 0 one honest pre-launch Escalation reason across `:277`, `:489`, `:610` and `:1427`: correct, but four sites and several fixtures change; (d) reject 0 at config load: fails closed at startup, and an existing config with 0 stops the orchestrator.

**Recommendation:** (a) Pin today's cap-0 behaviour in step 2 and document it in RUNBOOK; do not file the drafted issue as written. Only if a live config uses 0, file (c) or (d). Confidence: medium.

**Why:** The real defect is the misleading reason, not the refusal to launch, and a narrow pre-check edit cannot fix the reason because the next check fires with an equally misleading one. Nobody in the repo sets the knob to 0. The cost is that an operator who does set 0 still gets a wrong triage hint until (c) or (d) lands.

**Best case against:** The drafted fix is the smallest change and stops sending the operator to look for a foreign worktree writer that does not exist; this amended the first recommendation, which proposed that fix, after tracing the `:610` and `:1427` checks.

**Gates:** No refactor step waits; step 2 must pin the cap-0 behaviour so step 3's `over_cap` property test matches today.

**If wrong:** A wrong Escalation reason persists only for cap-0 configs; any later fix is reversible.

**Only you know:** Whether any live repo config on your host sets `watchdog.max_auto_redispatch` to 0, and what you meant it to do.

**Unblocks:** `zero-cap-escalates-as-blocked-environment` (filed as issue 3359) (under the recommendation it is replaced, not filed as drafted).

### RLD-Q9. Fix the fresh dry-run's dispatch-blocked overreport
**Decide:** Approve step 10, so `dispatch --dry-run` stops reporting "would dispatch" for issues the State cache marks `escalated` or `dispatch_failed` past the cap, and decide whether it lands before or after step 9's extraction.

**Today:** The live fork excludes such issues (`src/charlie_work/orchestration/dispatch_state.py:876-889`, filter `:903`); the dry-run scan (`:343-368`) and filter (`:386-395`) lack that arm despite the comment "Same dispatchability logic as the real dispatch" at `:345`. A failing test reproduces it. The gap appears only when labels still say ready while the State cache says otherwise, since `_is_dispatchable` already rejects terminal and active labels (`src/charlie_work/orchestration/state_maintenance.py:527-532`); the dry-run also omits the operator-claim set, so `_is_dispatchable` reloads state per issue (`:536-538`), correct but slow.

**Options:** (a) approve step 10 after step 9 as ordered; (b) approve and land it first as a standalone fix, step 9 becomes an optional dedup; (c) decline: the dry-run keeps overreporting.

**Recommendation:** (b) Land a standalone fix adding the `dispatch_blocked` arm with `self.host.clock.now()` and the same strict `>`, and in the same PR pass the operator-claim set from the dry-run's snapshot; treat step 9 as optional afterwards. Confidence: high.

**Why:** The dry-run's job is to report what live would do, and the fix is a few read-only lines with no on-disk change and no automated consumer found. Doing it first delivers the value even if step 9 never lands. The cost is the arm written twice until step 9 or a parity row removes the copy.

**Best case against:** The practical gap is mostly `dispatch_failed` issues still carrying the ready label, so the standalone fix is low-value and duplicates the arm until step 9.

**Gates:** Steps 9 and 10; independent of the Rework steps.

**If wrong:** A dry-run report change only; live dispatch is untouched.

**Only you know:** Whether you read "would dispatch" counts from fresh dry-runs in any personal script outside the repo.

**Unblocks:** `fresh-dry-run-ignores-dispatch-blocked` (filed as issue 3340) (add the claim-set change to it).

### RLD-Q10. Collapse the three cap Escalation write blocks later
**Decide:** After this round, should a later round fold the three cap Escalation write blocks and repeated result dicts into a shared apply step, or does the work stop at classification plus remedy requests?

**Today:** The three blocks (`state_dispatch_rework.py:774-927`) each call `save_state` before the label write (`:811-812`, `:883-884`, `:926-927`), the ordering the design protects by not moving them. The no-op block persists reason `redispatch_cap_exceeded` while its Event says `no_op_rework_cap_exceeded` (`:793`, `:806`).

**Options:** (a) stop at classification plus remedy requests and the Restart intensity owner; (b) plan an apply step later: less duplication, but it moves the save-before-label orderings.

**Recommendation:** (a) Stop here for now; decide on an apply step only after steps 5 and 8 have run in production, and only with step 1's effect-order pins in place. Confidence: high.

**Why:** The blocks are where the ordering invariants live, the duplication is stable and pinned end to end, and moving orderings in the same round as the classification rewrite stacks two risks. The cost is three copies of one pattern.

**Best case against:** One apply step would hold save-before-label in one place instead of three copies that can drift, and would expose the no-op block's extra phantom stamp at `:787`.

**Gates:** Nothing in steps 0 to 11.

**If wrong:** Deferring costs duplication only; doing it early risks a double dispatch or a lost label write that is hard to diagnose.

### RLD-Q11. Tighten write-gate baselines before the refactor
**Decide:** Approve step 0: lower the write-gate baselines for `state_dispatch_rework.py` from 36 to 20 and `dispatch_state.py` from 30 to 25, landed first.

**Today:** The ratchet fails only when a module's out-of-predicate raw write count exceeds its baseline (`tests/test_write_gate_enforcement.py:689-703`, `:1824-1831`). The scanner counts 20 and 25 against baseline files holding 36 and 30, so the "count stays 20" gates in steps 4, 5, 8 and 9 cannot fail today.

**Options:** (a) approve: any step adding a raw write in these files fails; (b) decline: 16 and 5 units of slack hide new raw writes.

**Recommendation:** (a) Approve and land step 0 first as its own PR, with an audit-trail comment line in each baseline file. Confidence: high.

**Why:** It is a two-line test-data change with no runtime effect that makes the refactor's write-gate claims checkable. The cost is that an in-flight PR legitimately adding a raw write must route it through the write gate or an exemption marker.

**Best case against:** An in-flight Worker PR that adds a raw write to either file would suddenly fail the ratchet.

**Gates:** Precedes steps 4, 5, 8 and 9; steps 1 to 3 can run in parallel.

**If wrong:** A blocked in-flight PR, fixed by routing through the write gate; trivially reversible.

**Only you know:** Whether any open Worker PR currently adds a raw `save_state`, `append_event` or similar call to either file.

### RLD-Q12. Glossary entry and ADR for the cap owner
**Decide:** Should "remedy" enter `CONTEXT.md`, and should the single owner of Restart intensity comparisons be recorded and enforced?

**Today:** `CONTEXT.md` defines Restart intensity (`:197-198`) and Salvage (`:111-113`) but not "remedy", which the design uses only as a two-member code enum. ADRs (architecture decision records) 0001 to 0010 exist and none covers cap comparison conventions; the repo already enforces single-owner rules with guard tests (for example `tests/test_dead_rework_exemption_guard.py`).

**Options:** (a) add "remedy" to `CONTEXT.md`; (b) keep "remedy" a code name and write a short ADR in the step 3 PR; (c) (b) plus a guard test in the step 7 or 8 PR that fails on a new comparison against `watchdog.max_auto_redispatch` outside `restart_intensity`; (d) neither.

**Recommendation:** (c) No glossary entry; ADR in step 3 recording the single-owner rule and the BEFORE/AFTER moment convention; guard test once the inline comparisons are gone. Confidence: medium.

**Why:** "Remedy" has no operator-facing surface, so a glossary entry adds vocabulary without a reader. An ADR records why, but only a guard test stops a later Worker adding a sixteenth inline comparison. The cost is one short document and one cheap scan test.

**Best case against:** An ADR alone does not stop regression; this amended the first recommendation, which proposed only the ADR, to add the guard test.

**Gates:** ADR rides with step 3, guard test with step 7 or 8; nothing is blocked.

**If wrong:** Negligible either way.

### RLD-Q13. Hold concurrent Rework work during steps 4 and 5
**Decide:** Land steps 4 and 5 back to back while other Rework dispatch work waits behind the Dependency gate, or let small PRs interleave?

**Today:** Between steps 4 and 5 the dry-run uses the new decision while the live path still uses its old copy (`state_dispatch_rework.py:261-336` versus `:467-681`), so a fix landed on the live copy in that window breaks parity. The design already asks for steps on this file to run as a Dependency gate chain.

**Options:** (a) back to back, holding only issues that touch the two classification loops behind the step 5 issue; (b) interleave: any live-copy fix must be ported into the new decision before step 5.

**Recommendation:** (a) Run steps 4 and 5 as a Dependency gate chain and hold only issues touching `:261-336` and `:467-681`; everything else, including the defect fixes and steps 9 and 10, interleaves. Confidence: high.

**Why:** Keeping the parity window short is cheaper than porting fixes into the new decision under review, and the narrow hold keeps throughput. The cost is a delay of about two PR cycles for any Rework dispatch issue filed in that window.

**Best case against:** The step 1 parity file fails in CI the moment a live-copy fix diverges, so the gap is self-detecting and the hold may be unnecessary.

**Gates:** Steps 4 and 5 and any concurrent issue touching the classification loops.

**If wrong:** Too broad a hold costs brief throughput; too narrow costs a ported fix; both recoverable.

**Only you know:** Which Rework dispatch issues are queued or in progress now, and whether any is urgent enough to land before step 4.

### RLD-A1. Proceed with the whole round or a staged half
**Decide:** Accept all of steps 0 to 11, or accept the lower-risk half now and make the live-path rewrite (steps 4 and 5) conditional?

**Today:** The design concedes that the dispatch-side drift only affects the Rework dry-run report and that live correctness rests on orderings (design section 11). No automated caller of the Rework dry-run was found in `src/` (not exhaustive). Steps 1 and 2 are test-only, and reading the sites for them already surfaced the defects in RLD-A2.

**Options:** (a) accept steps 0 to 11; (b) accept steps 0 to 3 and the defect fixes now, decide on 4 and 5 after reading the step 1 and step 2 pins, then 7 and 8; (c) reject the round and file only the defect fixes.

**Recommendation:** (b) Accept steps 0 to 3 and the RLD-A2 defect issues now; make steps 4 and 5 conditional on you reading the step 1 and step 2 results; steps 7 and 8 follow step 3. Confidence: medium.

**Why:** Steps 0 to 3 are low risk and give the cap comparison one owner with no behaviour change, while steps 4 and 5 rewrite the busiest file mainly for a dry-run benefit and should earn their place with pins in hand. The cost is a slower route to a single Rework decision.

**Best case against:** Steps 0 to 3 plus the defect fixes capture most of the value, so (c) gets the real behaviour improvements without ever rewriting the busiest file.

**Gates:** Steps 4 and 5 wait on your reading of steps 1 and 2.

**If wrong:** If you wanted the full round, the delay is two test PR reviews; nothing is lost.

**Only you know:** How much you value an accurate Rework dry-run report day to day.

### RLD-A2. Which confirmed defects to file and when
**Decide:** Which defects found while checking the design should be filed as separate issues, and where do they land relative to the refactor steps?

**Today:** The design pins every divergence unchanged. Seven defects were identified: raw death tally in the restore (`effects_rework.py:284-314`), throttle-arm death-history truncation (`:287`, `:374-375`), throttle escalation at the no-open-PR reclaim (`decide_dead_sessions.py:172-175`, RLD-Q5), `worker_death_loop` auto-clear not resetting `redispatch_at` (`unescalate_reset_fields.py:463`, RLD-Q3, inferred from reading), the double stamp (RLD-Q2), the cap-0 Escalation reason (RLD-Q8), and the fresh dry-run overreport (RLD-Q9). Five have failing reproductions and drafted issues; the reclaim throttle case and the reset case have no draft.

**Options:** (a) file each as its own issue with a failing test first, landing after step 2 and before the step that wraps its site; (b) fold fixes into the refactor steps: breaks the behaviour-neutral rule; (c) file nothing until the refactor ends.

**Recommendation:** (a) File the raw-tally fix with the throttle-arm write folded in as one issue, and the reclaim throttle, reset, double-stamp and dry-run fixes as separate issues, each after step 2; the double-stamp issue must name `tests/test_charlie_work_classify_dead_rework.py:394` and `:504`. Do not file the cap-0 fix as drafted; make it a RUNBOOK change plus the RLD-Q8 question. Confidence: medium.

**Why:** Each fix is small, local and fits one Worker in one PR; landing after step 2 makes each flip a pinned row explicitly, and landing before step 7 or 8 lets `restart_intensity` reproduce the corrected rule. None touches the classification loops that steps 4 and 5 rewrite. The cost is two issues (reclaim throttle, reset) still needing drafts and a reproducing test.

**Best case against:** The first list mixed confirmed defects with fixes that fail their own premise (cap 0), flip existing pins (double stamp) or have little standalone value (throttle-arm write); this amended it to fold, re-scope and drop those.

**Gates:** Every defect issue waits on step 2; raw-tally, reset and double-stamp fixes before step 7; reclaim throttle after step 3; dry-run fix independent.

**If wrong:** A defect that proves intentional shows up in its reproducing test and the issue closes with no code change.

**Only you know:** Whether any of these is already filed or deliberately accepted on your side.

**Unblocks:** issue drafts `restore-counts-raw-deaths-outside-window` (filed as issue 3358), `throttle-restore-truncates-death-history` (filed as issue 3358), `rework-restore-double-stamps-redispatch` (filed as issue 3357), `fresh-dry-run-ignores-dispatch-blocked` (filed as issue 3340).

### RLD-A3. Rename ReworkDecision before step 4
**Decide:** The design names its new union `ReworkDecision` and tells new code to say "outcome". Rename before step 4?

**Today:** `CONTEXT.md` avoids "Decision" and "outcome" only as synonyms for Verdict (`:138-140`) and "Outcome" for Worker fate (`:191-192`), and itself uses "outcome" elsewhere (`:204`, `:261`). The State cache already stores the Verdict as `decision` in this lane (`state['prs'][n]['decision'] = 'request_changes'`, read by the unchanged-head checks), and the neighbouring recorder is `worker_launch_outcome` (`state_dispatch_rework.py:1484`).

**Options:** (a) keep `ReworkDecision` and "outcome"; (b) rename and ban "outcome" in new code; (c) rename `ReworkDecision` (for example `ReworkLaunchPlan`) and allow "outcome" only where it cannot be read as a Verdict or Worker fate.

**Recommendation:** (c) Rename before step 4, keep "site" and "branch", and allow "outcome" where unambiguous. Confidence: medium.

**Why:** Names are free before the first PR and noisy after the parity and table tests exist, and "decision" next to a Rework collides with the persisted Verdict field. A blanket "outcome" ban would be stricter than the glossary and clash with `worker_launch_outcome`. The cost is a rename in the design text.

**Best case against:** The glossary does not ban "outcome" outright; this amended the first recommendation, which dropped "outcome" from new code entirely.

**Gates:** Step 4, and step 1 helper names if they mention the type.

**If wrong:** A later rename touches several new files and tests; easy but noisy.
