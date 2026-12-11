# Open decisions: Reconcile read-only

Part of the [decision register](README.md). Design: [`../2026-12-11-deepening-reconcile-readonly.md`](../2026-12-11-deepening-reconcile-readonly.md).

Status on 2026-12-11: the Operator approved the recommendation on every entry in this file, so each "Recommendation" line is the decision. The defect issues for the entries listed in section 2 of the README are filed. The text below is as written at review time, so a mention of a drafted issue means the issue now named on the entry's Unblocks line.

The design (`docs/design/2026-12-11-deepening-reconcile-readonly.md`, proposed, not accepted) makes Reconcile's detection read-only by construction. It stops read-only and dry-run Reconcile from killing Workers and touching Sidecars, fixes a self-deadlock on the state lock, moves the launch-stall Tripwire into the Supervisor, gives dead-Worker disposition a single owner (the dead-worker sweep), deletes Reconcile's weaker second copy of that disposition, and collapses four pull request (PR) list walks into one snapshot per round, across 13 migration steps. Sixteen decisions follow: the doc's twelve open questions (REC-Q1 to REC-Q12), three added decisions (REC-A1 to REC-A3) and one choice that a drafted issue waits on (REC-D1).

### REC-Q1. Launch-stall Tripwire follows the watchdog master switch
**Decide:** Once the launch-stall kill moves into the Supervisor's stalled sweep, should it obey `watchdog.enabled` (so a repo with it off has no launch-stall Tripwire), run regardless, or get its own switch?

**Today:** The kill lives in `detect_drift` (`src/charlie_work/reconcile.py:1708-1739`) and ignores `watchdog.enabled`; the stalled sweep returns `[]` at once when that switch is off (`src/charlie_work/dead_worker_sweep/apply_stalled.py:397`). The predicate never checks the Adapter kind, but in production only the external Devin shim writes the marker line, so in practice the Tripwire fires only for Devin Workers. A comment at `src/charlie_work/orchestration/reap_loop.py:153-155` records a sibling Devin shim repo that turned `watchdog.enabled` off to work around shim log-mtime blindness.

**Options:** (a) follow `watchdog.enabled`: one switch, one meaning, but a repo with it off loses the Tripwire after step 7; (b) run regardless: a Tripwire under `watchdog.*` that ignores its own master switch, plus a second gate shape in the shell; (c) own enable knob: one more config field and validation rule, two switches for one Supervisor.

**Recommendation:** (a) Follow `watchdog.enabled`, and gate step 7 on confirming that no registered repo runs Devin Workers with `watchdog.enabled` false (or turning it back on there); add the launch stall row to the RUNBOOK Tripwire table. Confidence: medium.

**Why:** With the switch on, the row only buys about 15 minutes over STALLED, which catches the same frozen log after `stall_minutes` (20) once the probe has been conclusive and stale (`src/charlie_work/worker.py:750-769`), and no code branches on `failure_kind` `launch_stalled`. With it off, nothing else catches an alive Worker hung at the shim: the dead-worker sweep ignores alive Workers (`src/charlie_work/worker.py:569-570`), so the Worker holds its slot indefinitely. That cost lands exactly on the kind of repo that turned the switch off, which is why it is a hard gate on step 7 and not a footnote.

**Best case against:** The one documented repo with the switch off is the only kind of repo where this Tripwire can fire, and today it still has the kill there; following the switch removes it from the one population that needs it.

**Gates:** Shapes step 5 (where the row sits) and gates step 7; steps 1 to 4 can start.

**If wrong:** A Devin shim repo with the switch off accumulates hung Workers holding slots; reversible by turning the switch on or reverting step 7 before step 8 deletes the block.

**Only you know:** Whether any registered repo runs Devin Workers with `watchdog.enabled` false today, and whether that workaround is still needed now that #280 probe corroboration exists.

### REC-Q2. Bound the launch-stall row to the launch window
**Decide:** Before the launch-stall check runs every Repo pass instead of every 30 minute Reconcile, should `launch_stall_grace_minutes` be raised, or the row be limited to the launch window?

**Today:** The predicate (`src/charlie_work/worker.py:111-138`) requires a Sidecar log of at most 1 kilobyte, the shim marker, log mtime older than the 5 minute grace (`src/charlie_work/config.py:2111`) and a probe that is neither fresh nor inconclusive. The worktree probe source uses a 45 minute threshold when files changed, else a start-time baseline with threshold 0 (`src/charlie_work/post_mortem.py:947-964`), so a Devin Worker that has edited nothing is killable once its Devin sources go quiet for 5 minutes. Moving to per-pass sampling multiplies that exposure for Workers in a long read or plan phase.

**Options:** (a) leave as is: exposure rises from one sample per 30 minutes to one per Repo pass; (b) raise the grace to 10 or 15 minutes: every real launch stall is caught later, narrowing the row's only advantage over STALLED; (c) bound the row to the launch window: launch stall only while young, STALLED owns the Worker after that.

**Recommendation:** (c) Keep the grace at 5 minutes and fire `launch_stalled` only while the Sidecar log's mtime age is at most `watchdog.stall_minutes`; build it into step 5 and state it as part of that step's behaviour change. Confidence: medium.

**Why:** Past `stall_minutes`, STALLED in the same sweep already catches a Worker frozen at the shim, so keeping the row live there adds exposure without coverage. Bounding on log age (which the predicate already computes, `src/charlie_work/worker.py:125-127`) splits the range exactly: launch stall between grace and `stall_minutes`, STALLED above, with no gap, no overlap and no `started_at` parse. Cost: one more condition, and a Worker frozen past 20 minutes is reported as `stalled` instead of `launch_stalled`, a reporting difference only.

**Best case against:** The original proposal bounded on age since `started_at`, which adds a parse failure mode and leaves a gap where a shim line written a few minutes after start is too young for STALLED but the Worker is too old for the row; the best case against amended the bound to log age for that reason.

**Gates:** Step 5; does not block steps 1 to 4.

**If wrong:** A launch stall that only shows after 20 minutes is still killed by STALLED under a different `failure_kind`; reversible by removing one condition.

**Only you know:** How often `launch_stalled` kills occur compared with `stalled` kills on Devin repos, and whether Devin read or plan phases routinely go more than 5 minutes without a `sessions.db` row.

### REC-Q3. Accept the hand-off delay after a launch-stall kill
**Decide:** After the Supervisor kills a launch-stalled Worker, the issue returns to Ready only when the dead-worker sweep reclaims it, up to about 15 minutes later. Accept that delay, have the stalled sweep reap, or treat a `launch_stalled` stamp on a dead Worker as confirmed dead?

**Today:** Reconcile kills, stamps, reaps the Sidecar and (with no open PR) relabels in one call (`src/charlie_work/reconcile.py:1720-1778`). The stalled sweep's `_reap_flow` kills and stamps but never reaps (`src/charlie_work/dead_worker_sweep/decide_stalled.py:146-196`), and the dead-worker sweep defers a dead Worker while real activity is fresh within `stall_minutes` (`src/charlie_work/worker.py:646-651`). A dead, unreaped Sidecar holds no dispatch slot: live counts include only alive pids (`src/charlie_work/live_session_count.py:149`, `src/charlie_work/host/sessions.py:67-70`).

**Options:** (a) accept the delay: the same path every STALLED kill already takes; (b) stalled sweep reaps and relabels: a second owner of dead-Worker disposition, which this design exists to remove; (c) treat the stamp as confirmed dead: a special case inside `is_worker_confirmed_dead`, the single enforcement point from #343 and #755.

**Recommendation:** (a) Accept the delay, on condition that REC-A1 lands before step 5. Confidence: medium.

**Why:** It keeps one owner and one enforcement point and matches every existing STALLED kill. Without REC-A1, the periodic Reconcile in the same Repo pass can return the issue to Ready while the dead Sidecar remains, bypassing the Restart intensity cap step 5 claims. Cost: launch-stalled issues reach Ready up to about 15 minutes later, and for `api` Workers the budget-ledger settlement done by the reap waits too (in production they never write the shim marker).

**Best case against:** Today one Reconcile call kills, reaps (settling the api-budget ledger) and relabels; option (c) would close the gap at once instead of deferring reap and settlement to another sweep.

**Gates:** Step 5; REC-A1 must land before it.

**If wrong:** Up to 15 minutes of extra latency per launch-stalled issue and no held slot; option (c) can be adopted later as a small separate change.

**Only you know:** Whether up to 15 extra minutes before Ready on launch-stalled issues matters for throughput on the Devin repos.

### REC-Q4. `charlie mop-up --fix` adopts dead-worker sweep disposition
**Decide:** Is it acceptable that `charlie mop-up --fix` takes the dead-worker sweep's disposition (Restart intensity cap, scope check, Park, its own event kinds) and stops emitting `reconcile` events for the five Worker drift kinds and the eight `DriftItem` keys that go away?

**Today:** The five kinds (`provider_throttle_detected`, `dead_worker_failure_kind`, `session_failed_escalated`, `session_unpublished_work_salvaged`, `session_failed_relabeled`) are produced at `src/charlie_work/reconcile.py:1760-2022` and applied at `:3316-3453`; the eight keys are set only by the Worker block and reach JavaScript Object Notation (JSON) output through `asdict` (`src/charlie_work/orchestration/misc_reconcile.py:245-250`). Inside the repo, the only `reconcile` payload kinds anyone reads are `merged_outside_orchestrator` and the `terminal_state_stale` filter (`src/charlie_work/dashboard/rollup_flow_handlers.py:81-85`, `src/charlie_work/dashboard/rollup.py:364`).

**Options:** (a) accept: `charlie mop-up --fix` gets the stronger disposition and the old copy can be deleted in step 8; (b) keep the Reconcile copy: two disagreeing dispositions stay, and steps 8 and 9 cannot happen.

**Recommendation:** (a) Accept, after you confirm no consumer outside the repo reads those kinds or keys; note in the step 6 PR that `charlie mop-up --fix` dispositions now appear in dashboard metrics and in `attempt_resume`'s death lookup. Confidence: high.

**Why:** No in-repo reader of the five payload kinds or eight keys exists. The top-level `session_failed_relabeled` and `session_failed_escalated` events the sweep emits are already read by the dashboard (`src/charlie_work/dashboard/rollup_derive.py:118`, `src/charlie_work/dashboard/metrics_quality.py:69`), so the switch adds coverage. Costs: an issue the old copy returned to Ready may now be escalated by the cap, the sweep spends GitHub reads before Reconcile's budget check, and `reconcile` payloads lose `reason` and `failure_kind` for these kinds.

**Best case against:** A manual `charlie mop-up --fix` will now move dashboard quality and flow series and can veto a throttle-resume through `attempt_resume.latest_death` (`src/charlie_work/attempt_resume.py:59-73`), which it never did before.

**Gates:** Step 6, and through it steps 8 and 9.

**If wrong:** An external script reading these kinds silently sees nothing; step 6 reverts cleanly before step 8, after which restoring means reverting a large deletion.

**Only you know:** Whether any script, scheduled task, notebook or dashboard outside this repo parses `charlie mop-up` JSON drift entries or queries `events.db` for `reconcile` events with one of the five payload kinds.

### REC-Q5. Read-only Reconcile stops previewing Worker repairs
**Decide:** Read-only and dry-run Reconcile will no longer show what would happen to dead or launch-stalled Workers. Accept that loss, or build a dry-run-safe preview?

**Today:** The "preview" is a mutation: the confirmed-dead block persists the probe counter, records failures and reaps Sidecars whenever `skip_dead_session_sweep` is False, which `charlie mop-up` passes (`src/charlie_work/reconcile.py:1783-1791`, `src/charlie_work/orchestration/misc_reconcile.py:79-83`); the launch-stall relabel item is emitted only inside the kill branch (`src/charlie_work/reconcile.py:1741-1781`). The dead-worker sweep itself is not dry-run safe. `charlie roll-call` already shows health for every live Sidecar, DEAD included (`src/charlie_work/cli.py:199`, `docs/RUNBOOK.md:937-939`).

**Options:** (a) accept the loss: the report covers label and State cache drift only, with no `dead_worker_failure_kind`, `provider_throttle_detected`, `session_unpublished_work_salvaged` or launch-stall `session_failed_relabeled` items; (b) build a pure-read prediction path (classify without stamping or probe-counter persist): real value, but new surface in a sweep the design leaves alone.

**Recommendation:** (a) Accept the loss and point operators to `charlie roll-call` in the RUNBOOK mop-up section, written knowing that once REC-A1 lands read-only Reconcile lists nothing for a dead Worker whose Sidecar exists. Do not file the preview follow-up unless you ask for it. Confidence: high.

**Why:** The capability being lost only ever existed as a mutation, and a real preview needs the decide stage to run without its `record_failure` and classify side effects, which the design marks as a non-goal. Which Workers are dead stays visible through `charlie roll-call`. Cost: you run `--fix` without knowing in advance which issues will be escalated, Salvaged or returned to Ready.

**Best case against:** Option (a) leaned on `issue_active_label_no_open_pr` still showing a dead Worker's issue, but REC-A1 makes that backstop skip any issue with a Sidecar, so read-only Reconcile shows nothing at all for a dead, unreaped Worker; the best case against amended only the RUNBOOK wording, not the choice.

**Gates:** Step 4 (and the `readonly-reconcile-mutates-host` issue) and step 8; nothing waits on the follow-up.

**If wrong:** A preview can be added later without undoing anything.

**Only you know:** Whether you run read-only `charlie mop-up` to decide whether to run `--fix` on dead Workers.

**Unblocks:** `readonly-reconcile-mutates-host` (filed as issue 3343).

### REC-Q6. Land the requeue-cap lock fix now, standalone
**Decide:** Should step 3 (the requeue-cap check reads the State cache already in hand instead of re-taking the state lock) land first as its own issue, or be held?

**Today:** `_reconcile_locked` holds the state lock around every detector (`src/charlie_work/orchestration/misc_reconcile.py:115-188`). `_mergequeue_requeue_capped` calls `load_state_locked` (`src/charlie_work/reconcile.py:543`), the per-path `threading.Lock` is not reentrant (`src/charlie_work/state.py:451-458`), and the `except` at `src/charlie_work/reconcile.py:550` does not catch `StateLockBusy`. One open, approved, stale Aviator-`blocked` PR therefore makes every Reconcile on its repo wait 30 seconds and return "reconcile deferred: state lock held" (`src/charlie_work/orchestration/misc_reconcile.py:251-252`); reproduced with a failing test.

**Options:** (a) land step 3 now: Reconcile stops deferring and the capped re-add starts running; (b) hold it: every Reconcile on an affected repo keeps deferring and holds the lock slot 30 seconds each time.

**Recommendation:** (a) Land step 3 now as its own issue, add a test that calls the detector while the state lock is held, then watch `reconcile` events with payload kind `aviator_stale_blocked` whose fix re-adds the merge-queue label. Confidence: high.

**Why:** It is a live defect: one PR blocks every drift repair on its repo, not just this one. Passing the dict the caller already holds keeps the #2743 cap; catching `StateLockBusy` and failing open would bypass it. Cost: a re-add that has never run in production starts running (bounded by `mergequeue_requeue_cap` per head), and the existing fail-open on a malformed counter becomes reachable.

**Best case against:** The fix turns on a never-exercised re-add path, and existing tests (`tests/test_reconcile_aviator.py`) call the detector outside the lock, so a regression in the lock-passing could go unseen without the added test.

**Gates:** Nothing; land before step 11, which changes the same signatures.

**If wrong:** At most `cap` extra merge-queue labels per head; one small revert, or set `auto_merge.mergequeue_requeue_cap` to 0.

**Unblocks:** `requeue-cap-reenters-state-lock` (filed as issue 3335).

### REC-Q7. Evidence-based soak between steps 5 and 7
**Decide:** How long, and on what evidence, should step 5 (Supervisor owns the launch-stall kill) soak before step 7 (Reconcile stops killing)?

**Today:** Between the two steps both owners exist; the stalled sweep runs first in the Repo pass (`src/charlie_work/orchestration/reap_loop.py:115`) and Reconcile's block needs an alive Worker (`src/charlie_work/reconcile.py:1710`), so after a sweep kill Reconcile should not fire. A `reconcile` event with `failure_kind` `launch_stalled` is emitted only when the killed Worker's issue is OPEN, has active labels, has no open PR and the round applied fixes (`src/charlie_work/reconcile.py:1746-1777`); every other Reconcile kill leaves no event. Launch stalls happen only on Devin shim Workers, so they may be rare.

**Options:** (a) fixed calendar soak (for example 7 days): may observe zero launch stalls and prove nothing; (b) calendar floor plus `events.db` exit conditions: proves the new owner acts and the old one is quiet; (c) no soak: a gap in the new row goes unseen.

**Recommendation:** (b) Soak at least 7 days. In step 5, make the old Reconcile block leave an observable record on every kill, open PR or not. Exit when, on repos with `watchdog.enabled` true, at least one `session_stalled` event with `failure_kind` `launch_stalled` has appeared and the old block has recorded zero kills. Extend to 14 days if Devin repos exist but no launch stall occurs, then proceed on the second condition alone; 3 days suffices if no repo runs Devin Workers. Confidence: medium.

**Why:** A calendar window alone can pass without exercising the new row, and as originally proposed the "old owner quiet" check saw only the no-open-PR branch. One log line in step 5 makes it complete with no new query machinery. Cost: step 7 may wait up to two weeks, which is cheap because Reconcile's block is harmless while the sweep kills first.

**Best case against:** The original exit condition could read zero while Reconcile still kills (rework Workers with an open PR, dry-run passes) or non-zero for an expected reason (repos with `watchdog.enabled` off); the best case against amended the condition to record every kill and scope both checks.

**Gates:** Step 7, and through it steps 8 and 9; steps 6, 10 and 11 can proceed during the soak.

**If wrong:** Too short means a gap appears after the fallback is gone (revert step 7); too long only delays cleanup.

**Only you know:** Which registered repos run Devin Workers, and the historical weekly rate of Reconcile launch-stall kills, which sizes the window.

### REC-Q8. One batched deletion PR under one exemption
**Decide:** Should all test-leaf removals go into one batched deletion PR (step 8) needing one human-applied collect-only exemption label, as planned?

**Today:** The collect-only gate fails a PR that removes test leaves and passes one that only adds them (`src/charlie_work/collect_only_gate.py:87-105`). Continuous integration (CI) reads the PR's live labels for the exemption (`.github/workflows/ci.yml:798-800`), whose name comes from config (`src/charlie_work/config.py:284`, default `collect-gate-exempt`). Step 8's tests import or patch the deleted names, so they cannot outlive the code.

**Options:** (a) one batched PR: one human action and a large all-deletion diff of code unreachable after step 7; (b) several smaller deletion PRs: one exemption each, and intermediate states with tests pointing at removed code.

**Recommendation:** (a) One batched PR. Before filing step 8, check that the two flag-pinning tests in step 9 can keep their names; if not, move their removal into step 8. If step 8 is too big for one Worker, split only where each PR deletes code together with its own tests. Confidence: high.

**Why:** Tests and code must leave together or the suite goes red, and one exemption keeps human toil to one step while the gate stays binding elsewhere. Cost: one large review and a wait on a human label, with no production impact while it waits.

**Best case against:** If step 9's flag-pinning tests can only be removed, not rewritten under the same names, step 9 becomes a second leaf-removing PR needing a second exemption; the best case against amended the plan to check that first.

**Gates:** Step 8 after the step 7 soak; step 9 follows.

**If wrong:** A split costs one more exemption label.

**Only you know:** Whether you will be available to apply the exemption label promptly once step 8's PR is open.

### REC-Q9. Stop after step 11 and order against other designs
**Decide:** Stop after step 11 or continue through steps 12 (split `detect_drift` into three passes) and 13 (`apply_fixes` as a handler table)? Which "Later" items are wanted, and how does this plan order against other December designs touching the same files?

**Today:** Steps 1 to 11 fix every defect and read-cost goal; 12 and 13 are readability rewrites of code that runs unattended with `fix=True` on every repo every 30 minutes (`src/charlie_work/config.py:882-889`), checkable only by the golden. gh-argv-edge moves `_fetch_snapshot` (`src/charlie_work/reconcile.py:269`; that design cites stale line numbers) and the page loops, adapter-launch-phases lists `record_failure` call sites that steps 5 and 8 change, and rework-launch-decision changes the Restart intensity verdicts step 2 pins.

**Options:** (a) stop after 11 and park 12 and 13: every safety goal met, precedence-regression risk never taken; (b) continue through 13: best readability, with the precedence risk the doc names.

**Recommendation:** (a) Stop after 11; park 12 and 13 until the golden has held across a few unrelated `reconcile.py` changes. Pull REC-A1 before step 5, do REC-Q10 right after step 11, leave the other "Later" items unfiled. Run steps 3 to 8 ahead of adapter-launch-phases (or have it re-count its call sites), serialize step 11 with gh-argv-edge's page-loop move, and land step 2 before rework-launch-decision's sweep steps or re-baseline it. Confidence: medium.

**Why:** The doc itself says 12 and 13 buy readability, not safety, and a precedence slip there relabels issues fleet-wide. Step 11 and gh-argv-edge both rewrite how `_fetch_prs` and `_fetch_issues` are reached, so in parallel they conflict on the same lines. Cost: `reconcile.py` stays one long function with shared mutable locals, and exemption comments drop only to five.

**Best case against:** Parking 12 and 13 indefinitely leaves the long function as the place the next mutation-in-detection bug hides, and the golden from step 1 is exactly the tool that makes them safe.

**Gates:** Nothing before step 11; decides whether issues for 12 and 13 are filed.

**If wrong:** 12 and 13 can still be filed later with nothing lost.

**Only you know:** Which of gh-argv-edge, adapter-launch-phases and rework-launch-decision are accepted and in what priority, which decides whose PRs re-baseline against whose.

### REC-Q10. Validate wedge bindings against the round's issue snapshot
**Decide:** Should the merge-queue wedge detector keep its own fail-open open-issue validator, or validate branch-name issue numbers against the round's issue snapshot?

**Today:** `detect_mergequeue_wedged` builds its validator with `build_branch_issue_validator(gh)` (`src/charlie_work/reconcile.py:993`), which returns None on any exception so the detector trusts the branch name (`src/charlie_work/github.py:505-512`), and fetches at most 500 open issues (`src/charlie_work/github.py:498-503`). A stale binding escalates the wrong issue to Human needed (`src/charlie_work/reconcile.py:1056-1058`). `detect_drift` already uses a snapshot validator with no fail-open path (`src/charlie_work/reconcile.py:1318-1328`).

**Options:** (a) keep the fail-open validator: one extra issue read per round and a wrong-issue Escalation possible during an outage; (b) validate against the OPEN-filtered snapshot: always validates, no extra read, no 500 cap.

**Recommendation:** (b) Use `build_branch_issue_validator_from_issues` on the round's snapshot, as its own small step right after step 11, kept out of step 11 so that step stays reads-only. Confidence: high.

**Why:** Once a round has a snapshot, a failed issue read already fails the whole round, so the fail-open branch protects nothing and only enables a wrong-issue Escalation. The snapshot validator already exists and restores the plan's one-issue-walk contract. Cost: in repos with more than 500 open issues, valid bindings the capped list used to reject are now accepted, plus one more PR.

**Best case against:** The fail-open path was deliberate (#1229) to keep the wedge sweep from blocking during an outage, and the docstring calls rejecting bindings past the cap "the safe direction".

**Gates:** After step 11; nothing earlier depends on it.

**If wrong:** Low; revert to `build_branch_issue_validator(gh)` in one place.

### REC-Q11. Glossary terms and the `dead_workers_reaped` key
**Decide:** Should `CONTEXT.md` gain "Dead-worker sweep", "Stalled sweep" and "Launch stall", and should the new `charlie mop-up` result key be `dead_workers_reaped`?

**Today:** `CONTEXT.md:183-185` defines the Supervisor as the sweep inside each Repo pass that checks Worker health and applies Tripwires, which the code calls the stalled sweep; it also handles Workers whose process is gone (`src/charlie_work/dead_worker_sweep/decide_stalled.py:3-6`, `CONTEXT.md:188`). The two sweeps differ in who owns disposition, not in liveness. The Repo pass result already uses a bare `reaped` key (`src/charlie_work/orchestration/reap_loop.py:747`).

**Options:** (a) add all three: "Stalled sweep" becomes a second name for the Supervisor; (b) add "Dead-worker sweep" and "Launch stall", and note in the Supervisor entry that code calls it the stalled sweep: one name per concept; (c) add none: the design's prose keeps undefined terms.

**Recommendation:** (b) Define "Dead-worker sweep" by what it owns (disposition of a Worker no longer alive: failure classification, Restart intensity, Park or Salvage, Sidecar reap), with "dead-session sweep" and "dead-session lane" as avoided terms; add "Launch stall" as a Tripwire; extend the Supervisor entry; use `dead_workers_reaped`. Confidence: medium.

**Why:** Two glossary names for one concept is the drift `CONTEXT.md` exists to prevent, and a liveness-based definition would overlap the Supervisor. `dead_workers_reaped` uses the canonical Worker term without colliding with the bare `reaped` keys. Cost: docs only, plus the design and ADR (architecture decision record) prose should say "Supervisor" where they say "stalled sweep".

**Best case against:** Defining the dead-worker sweep as acting on Workers "already gone" does not match the code, since the Supervisor also reaps dead Workers as exited; the best case against amended the definition to ownership of disposition.

**Gates:** Docs only; lands with the ADR or with step 6, where the key first appears.

**If wrong:** A docs rename and one JSON key, cheap before any outside consumer exists.

### REC-Q12. Record an ADR numbered at merge time
**Decide:** Should the outcome be recorded as an ADR, and should it be numbered ADR-0011?

**Today:** `docs/adr/` ends at 0010. Two other proposed (not accepted) designs also claim 0011: git-probes (`docs/design/2026-12-11-deepening-git-probes.md:276`, `:301`) and reviewer-claim (`docs/design/2026-12-11-deepening-reviewer-claim.md:309`, `:335`). The decision is easy to undo by accident by adding a kill or Sidecar write back into detection.

**Options:** (a) ADR-0011 as written: collides with other proposals claiming the number; (b) ADR numbered at merge time: no collision; (c) no ADR: the property rests on tests and a docstring.

**Recommendation:** (b) Record a new ADR with the next free number at merge, landed in the step 7 PR, covering: detection is read-only by construction; dead-Worker disposition belongs to the dead-worker sweep; the launch-stall Tripwire belongs to the Supervisor and follows `watchdog.enabled` (REC-Q1); `issue_active_label_no_open_pr` is the label-keyed backstop and respects Sidecars (REC-A1). Confidence: high.

**Why:** The design reverses a long-standing shape for reasons a later reader will not see in the code. Numbering at merge avoids an order fight among three designs, and writing it in step 7 avoids an ADR that describes a future state. Cost: one docs file.

**Best case against:** Amending ADR-0001 (labels are the lifecycle source of truth) would avoid a new number, but this decision is about read-only detection and single ownership, not labels, so folding it in would blur that record.

**Gates:** The step 7 PR.

**If wrong:** Renumbering a docs file.

**Only you know:** Which of the other designs claiming 0011 you have accepted, if any.

### REC-A1. Reconcile backstop skips issues that still have a Sidecar
**Decide:** Should `issue_active_label_no_open_pr` skip any issue that has a Sidecar (alive or not), and land as its own issue before step 5 instead of sitting in "Later"?

**Today:** The backstop excludes only issues with an alive Worker or those the old relabel block handled (`src/charlie_work/reconcile.py:2201-2208`). The periodic Reconcile runs after both sweeps in the same Repo pass (`src/charlie_work/pass_deadline.py:387`, `:424`) with `fix=True`, so after a Supervisor kill it can return the issue to Ready while the dead Sidecar remains, bypassing the Restart intensity cap. The same race already exists for STALLED kills (found by reading, not run).

**Options:** (a) pull it forward before step 5: step 5's cap claim becomes true and the race closes for STALLED kills too; (b) keep it in "Later": step 5 ships with a race that sometimes skips the cap.

**Recommendation:** (a) Pull it forward as its own issue before step 5; derive the skip set from all Sidecars (through the sessions Host port or `iter_workers` regardless of liveness), with a test showing no backstop item while the dead Sidecar exists and one after the reap. Confidence: medium.

**Why:** The fix is small and fails closed (skips rather than relabels), and the backstop's own docstring says its purpose is Workers whose Sidecar is already gone (`src/charlie_work/reconcile.py:2209-2214`). Cost: an issue whose Sidecar is never reaped is never relabelled by the backstop; the bound is the real-activity probe going stale (`stall_minutes`, or 45 minutes for the worktree source), since a fresh probe defers the dead verdict with no cap.

**Best case against:** The backstop's comment calls it "the only re-entrant, sidecar-independent path" (`src/charlie_work/reconcile.py:2211-2213`); tying it to Sidecars removes that property, so an unreaped Sidecar holds the issue in its active label indefinitely.

**Gates:** Must land before step 5; can be built alongside steps 1 to 4.

**If wrong:** A stuck Sidecar keeps the issue in its active label, visible in `charlie roll-call`; one condition to revert.

### REC-A2. Correct operator docs in the step that changes behaviour
**Decide:** Which PRs correct the false "Reconcile is read-only" statements and add the launch stall to the RUNBOOK Tripwire table?

**Today:** The `--fix` help says that without it "reconcile is strictly read-only" (`src/charlie_work/cli.py:241-242`), and `docs/RUNBOOK.md:200-205` says read-only Reconcile "mutates nothing" with "two gh list queries, zero writes"; both are false today. The Tripwire table (`docs/RUNBOOK.md:941-950`) omits the launch stall, and its header says nothing kills a Worker until you opt in, while STALLED and the launch stall kill by default. The plan edits only the help text, in step 6.

**Options:** (a) fix each statement in the step that makes it true: docs accurate as behaviour changes; (b) leave docs to the end: operators read false statements through weeks of soak.

**Recommendation:** (a) Step 4 corrects the help text and the RUNBOOK read-only paragraph; step 5 adds the launch stall row (default kill, 5 minute grace, launch-window bound from REC-Q2, follows `watchdog.enabled`) and corrects the table header; step 6 documents that `charlie mop-up --fix` runs the dead-worker sweep and returns `dead_workers_reaped`; step 11 corrects the read-count sentence. Confidence: high.

**Why:** Operators run read-only Reconcile on the strength of that paragraph, and a dry run that kills a Worker is the exact surprise it promises cannot happen. Pairing each edit with its behaviour change keeps every PR self-describing. Cost: a few lines per PR.

**Best case against:** Adding the row alone leaves the table header's "nothing kills until you opt in" false; the best case against amended step 5 to correct the header too.

**Gates:** Steps 4, 5, 6 and 11 each gain one docs edit.

**If wrong:** Docs only.

**Unblocks:** `readonly-reconcile-mutates-host` (filed as issue 3343) (its Change makes no docs edit; under this recommendation it also corrects the help text and the RUNBOOK read-only paragraph).

### REC-A3. File the two live defects now, independent of the design
**Decide:** Should defects 2.1 (detection kills and reaps under read-only and dry run) and 2.2 (Reconcile waits out its own state lock) be filed and fixed as standalone issues now, whatever you decide about the rest of the design?

**Today:** 2.2 is fixed entirely by step 3 (REC-Q6). 2.1 is fixed by step 4's guard, which depends only on the host-effects test from step 1. A dry-run Repo pass still kills through the periodic Reconcile because the Worker block ignores dry run (`src/charlie_work/reconcile.py:1710-1739`), and both are reproduced with failing tests.

**Options:** (a) file both now: the defects stop regardless of whether steps 5 to 13 are accepted; (b) tie them to accepting the whole design: they stay live until all 13 steps are decided.

**Recommendation:** (a) File two issues now: one is step 3 alone; the other is step 4 plus the host-effects test written as passing assertions, with `host_effects` defaulting to True so direct `detect_drift` tests stay green. Keep the golden and read-count pin in step 1. Confidence: high.

**Why:** Both defects are live in production paths and neither fix depends on the open questions. Folding the pin into step 4 saves one PR and an xfail-then-unmark round trip. Cost: step 1 shrinks and the plan's numbering shifts. The drafted host-effects issue leaves the verify round to the separately drafted `mop-up-fix-double-counts-probe-deferral`, so those two should land together or in order.

**Best case against:** Writing the pin as passing assertions means no commit shows it failing on today's code, though the PR can demonstrate that by running it against the base commit.

**Gates:** None; both can start now, and step 4's guard is what steps 5 and 7 build on.

**If wrong:** Low; the fixes stand on their own if the design is rejected.

**Unblocks:** issue drafts `readonly-reconcile-mutates-host` (filed as issue 3343), `requeue-cap-reenters-state-lock` (filed as issue 3335).

### REC-D1. Dry-run Repo pass stops reporting launch stalls
**Decide:** Once dry-run Reconcile stops killing, should a dry-run periodic Repo pass simply stop reporting launch stalls, or keep reporting them through a report-only path?

**Today:** The periodic Reconcile calls `_reconcile_locked(fix=True, skip_dead_session_sweep=True, dry_run=self.dry_run)` (`src/charlie_work/orchestration/state_pr_capability_lanes.py:317-321`), so under dry run it still reaches the launch-stall kill. The launch-stall relabel drift item is emitted only inside the kill branch (`src/charlie_work/reconcile.py:1741-1781`), so gating the kill with `host_effects=fix and not dry_run` also removes the report.

**Options:** (a) accept: a dry-run Repo pass reports no launch stalls until step 5 moves the row to the Supervisor, whose kill honours dry run; (b) keep a report-only launch-stall item under dry run: more code, and it must not imply that the slot was freed.

**Recommendation:** (a) Accept the quieter dry-run report, as the drafted issue's Change does. Confidence: medium.

**Why:** The safety outcome (no kill under dry run) is fixed either way, and a report-only item would be new code in a block steps 7 and 8 delete. Cost: until step 5, a dry-run Repo pass gives no launch-stall signal; `charlie roll-call` still shows the Worker.

**Best case against:** A report-only item preserves the one signal a dry-run Repo pass gives about a hung Devin Worker.

**Gates:** The `readonly-reconcile-mutates-host` issue (design step 4) only.

**If wrong:** A dry-run operator misses a launch-stall signal; a report-only item can be added later.

**Only you know:** Whether you rely on dry-run Repo passes to spot launch-stalled Workers.

**Unblocks:** `readonly-reconcile-mutates-host` (filed as issue 3343).
