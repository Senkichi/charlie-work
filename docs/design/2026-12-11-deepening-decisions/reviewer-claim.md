# Open decisions: Reviewer claim

Part of the [decision register](README.md). Design: [`../2026-12-11-deepening-reviewer-claim.md`](../2026-12-11-deepening-reviewer-claim.md).

Status on 2026-12-11: the Operator approved the recommendation on every entry in this file, so each "Recommendation" line is the decision. The defect issues for the entries listed in section 2 of the README are filed. The text below is as written at review time, so a mention of a drafted issue means the issue now named on the entry's Unblocks line.

The design (`docs/design/2026-12-11-deepening-reviewer-claim.md`) gives the hold a PR (pull request) head has on a Reviewer one owner: a `reviewer_claim/` package with a pure `step` function, shared predicates (`claimable`, `reap_view`, `cap_reached`) and one apply shell that both the PR path (`dispatch_reviews`) and the Local path (`_local_dispatch_reviewers`) adopt over 18 steps. Steps 1 to 10 are meant to change no behaviour; steps 11 to 17 converge the Local path on the PR path's rules. Thirteen decisions follow: eight open questions from the design, three added decisions, and two choices that drafted defect issues wait on.

### RC-Q1. Name the claim concept in CONTEXT.md
**Decide:** Add the claim concept to `CONTEXT.md` as "Reviewer claim" (as drafted) or as "Review claim", together with "Claimable", before any code lands.

**Today:** `CONTEXT.md` has no claim term (Reviewer and Reviewer cap at `CONTEXT.md:132-136`; Dispatchable is defined for issues only at `:13-15`). Operator-visible output already says "review claim": `src/charlie_work/cli.py:252`, `src/charlie_work/orchestration/state_review_reap.py:136` and `:188`, the `review_dispatch_claim` Event kind and the dashboard "Review claimed" milestone (`src/charlie_work/dashboard/drill/timeline.py:38`). The predicate name `_is_review_dispatchable` is pinned by `tests/test_dispatch_selection_split.py:345-346`.

**Options:** (a) "Reviewer claim" as drafted; existing CLI strings become a listed synonym or must change. (b) "Review claim" plus "Claimable"; matches existing output, no operator-visible string changes. (c) Defer vocabulary until code exists; later steps introduce names with no glossary anchor.

**Recommendation:** (b) Land step 1 first with "Review claim" (avoid: review lock, dispatch slot, Reviewer claim) and "Claimable" as drafted, noting `_is_review_dispatchable` is a pinned identifier; rename the design's `reviewer_claim/` package and `tests/test_reviewer_claim_*.py` file names before step 2 merges. Confidence: medium.

**Why:** Matching existing operator output is cheaper than renaming CLI text or tolerating a synonym. "Review lock" is a good avoid entry because `fleet_review_lock` is a different thing. The cost is a rename pass on the design doc and its file plan before step 2, whose files embed the term.

**Best case against:** Every neighbouring glossary entry uses "Reviewer" as the head noun, and the design already uses "Reviewer claim" in its package and test file names, so keeping it avoids a rename; the existing strings can be read as plain English.

**Gates:** Step 1 and every name in step 2 onward (step 2's test files carry the term).

**If wrong:** docs only and cheap before step 2; after step 4 a rename touches the package path and its importers in one mechanical PR.

**Only you know:** Whether you prefer "Reviewer" as the head noun for consistency with Reviewer and Reviewer cap over matching existing CLI output.

### RC-Q2. Record the claim policy in a new ADR
**Decide:** Record "claim policy has one owner; path differences are declared inputs" in a new ADR (architecture decision record), or as an amendment extending ADR-0009 to the Local path.

**Today:** ADR-0009 (`docs/adr/0009-reviewer-launch-exceptions-are-per-pr-failures.md`) records that `RealReviewLauncher.launch` returns every exception as a failure value; the Local path already uses the same port (`src/charlie_work/orchestration/local_lanes.py:941-959`). Its consequence bullet says a quota failure "rolls the claim back and arms the reviewer-quota backoff": the rollback half holds on the Local path (claim released and attempt refunded, `local_lanes.py:1025-1033`), but Local only records a Quota ledger restriction (`local_lanes.py:972-975`, `src/charlie_work/role_selection.py:530-550`) and never arms the backoff. `docs/adr/` holds 0001 to 0010 with no amendment precedent.

**Options:** (a) New ADR; keeps ADR-0009 about launch exceptions. (b) Amend ADR-0009; mixes an exception-handling decision with a state-ownership one and mostly restates what the port already covers. (c) No ADR; the next reader of `DispatchDifferences` has no record of why differences are inputs.

**Recommendation:** (a) Write a new ADR (next free number at merge, see RC-A1) in the step 9 PR, and fix ADR-0009 now with one sentence: on the Local path a quota or throttle tail still rolls the claim back and refunds the attempt but records only a Quota ledger restriction; the reviewer-quota backoff is armed only by `dispatch_reviews`. Confidence: high.

**Why:** The two decisions differ in kind, and step 9 is where `DispatchDifferences` first exists in code, so the step 10 PR (the riskiest) stays code-only. The ADR-0009 correction is an existing docs defect independent of the plan; it must name only the backoff half as false or it introduces a new inaccuracy. Cost: one ADR file and one small docs PR.

**Best case against:** An amendment is cheaper because ADR-0009 already governs the Local path through the shared port, and a module docstring on `DispatchDifferences` could carry the pattern without a new ADR file. The recommendation was amended to word the ADR-0009 fix precisely.

**Gates:** The docs part of step 9 (step 10 as the design wrote it); the ADR-0009 fix can land any time.

**If wrong:** docs only; a later ADR can supersede it at the cost of one file.

### RC-Q3. Local path quota consequence for issue #2089
**Decide:** For open issue #2089, give the Local path the per-repo reviewer quota gate, keep the ledger-only consequence (LEDGER_ONLY) as a declared difference, or defer to after step 10.

**Today:** The Local path consults the Quota ledger before any launch (`local_lanes.py:836-848` via `role_selection.select_for_config`, `role_selection.py:276-280`) and on a quota tail records a ledger restriction and stops the batch (`local_lanes.py:960-975`). What it lacks is the per-repo `reviewer_quota` record, probe cadence, `consecutive_probe_failures` backoff, the `review_quota_exhausted` Event and the quota alert digest (`src/charlie_work/workflow.py:5203-5252`).

**Options:** (a) Add the gate to the Local path now; closes the gap but adds probe semantics where the ledger already blocks relaunch, a Local behaviour change. (b) Keep LEDGER_ONLY declared and close #2089 item 1 with the step 3 parity test; no behaviour change, Local quota hits stay without an Event. (c) Decide after step 10; leaves #2089 open through ten steps although its evidence arrives at step 3.

**Recommendation:** (b) Keep LEDGER_ONLY as a declared difference and decide #2089 item 1 right after step 3 lands; if visibility is wanted, add an additive `review_quota_exhausted` Event on the Local quota hit rather than the full gate. Confidence: medium.

**Why:** The ledger already prevents a relaunch storm on the Local path, so the gate mainly adds probe cadence and alerts, a product choice rather than a defect fix. Deciding at step 3 uses the parity table as the app-level test #2089 asks for. Cost: Local quota exhaustion stays invisible in Events and alerts; the only trace is a ledger restriction with source `local_launch_quota_hit`.

**Best case against:** An operator running only Local repos gets no signal beyond a ledger row, so closing #2089 item 1 with a test and a note could bury the visibility gap the issue's author cared about.

**Gates:** No step if LEDGER_ONLY is kept (it is step 9's declared input); a "gate it" answer becomes a separate step after step 9 or a separate PR on today's code.

**If wrong:** a Local quota outage goes unannounced until noticed; adding the Event later is small and additive.

**Only you know:** Whether any production Local repo relies on quota alerts or digest emails, and how many Local repos run Reviewers today.

### RC-Q4. Which Local path behaviour changes, steps 11 to 17
**Decide:** Seven yes or no choices for the Local path: 11 stale and orphaned claims become claimable, 12 a failed claim with no `failed_at` becomes claimable, 13 shared selection (live-Reviewer in-flight count, escalated-issue skip), 14 turn-limit miss backstop, 15 per-host Reviewer process cap, 16 cap Escalation preconditions, 17 Event payload convergence.

**Today:** The Local scan counts every pending or dispatched claim as in flight, holds a failed claim via `is_claim_stale`, which returns False for an empty timestamp (`local_lanes.py:762-776`, `src/charlie_work/state.py:577-578`), escalates only at the attempt cap with a literal reason (`local_lanes.py:786-789`, `:800-832`), and clamps only by `max_concurrent_reviews` (`:795-798`), never reading `max_local_review_processes` (`src/charlie_work/config.py:994-998`). The stalled sweep runs earlier in the same Repo pass (`src/charlie_work/orchestration/reap_loop.py:214` then `:227`) and frees timestamped stale claims, and every current writer of a failed claim stamps `failed_at`. The Local `review_dispatch` payload is `{pr_numbers, local}` (`local_lanes.py:1034-1042`), which the rollup stores as launched 0 (`src/charlie_work/dashboard/rollup_derive.py:139-149`).

**Options:** (a) All seven yes as written; full convergence, including step 17's per-pass Events that start feeding the reviewers gauges from Local repos. (b) 11 to 14 yes, 15 yes as a standalone fix now, 16 no, 17 replaced by additive payload keys now; converges eligibility without changing Escalation semantics or gauges. (c) All no; the Local path keeps its own scan and two verified defects (process cap, zero-launch Event) stay.

**Recommendation:** (b) Order 11 and 12 before 13. If the RC-A3 process cap lands first, step 13 drops its `max_local_review_processes=0` override and step 15 is deleted; by the same logic, if the turn-limit fix (`local-turn-limit-miss-backstop-ignored`) lands before step 13, step 13 also drops `max_consecutive_turn_limit_misses=0` (design `:299`) and step 14 shrinks to the shared reason. Confidence: medium.

**Why:** 11 and 12 cost almost nothing (the sweep already frees most of those claims; 12 only affects hand-edited or legacy records), and 13 is the real reuse at the cost of the brief over-dispatch window the PR path already accepts. 14 matters when the miss cap is set below the attempt cap, and on defaults it fixes the Escalation reason that un-escalation resets by. 16 changes Escalation semantics with no defect behind it, and 17 as written changes dashboard gauges with no request behind it.

**Best case against:** Shipping the process cap early collides with step 13, which passes `max_local_review_processes=0` and would switch the early fix off again for steps 13 and 14, a regression window rather than a no-op. The recommendation was amended to add that condition.

**Gates:** 11 and 12 gate 13; 13 gates 14 and 15 as written; all wait on step 10 in the design except the standalone fixes.

**If wrong:** each step is one Local-only PR revertible alone; the largest visible effect is default Local Reviewer concurrency dropping from 3 to 2, undone by one config key.

**Only you know:** Whether any Local repo deliberately runs more than `max_local_review_processes` Reviewers and relies on the knob being ignored, and whether any external report reads `review_samples.launched` for Local repos.

**Unblocks:** issue drafts `local-turn-limit-miss-backstop-ignored` (filed as issue 3361), `local-max-local-review-processes-ignored` (filed as issue 3362), `local-review-dispatch-event-zero-launches` (filed as issue 3363).

### RC-Q5. Which dispatcher adopts the apply shell first
**Decide:** The Local path adopts the shared apply shell first (step 9, as proposed), or the PR path does.

**Today:** `dispatch_reviews` (`workflow.py:4152-5290`) runs on every GitHub repo and is named in 58 test files; `_local_dispatch_reviewers` (`local_lanes.py:732-1049`) runs only on Local backends and is named in 7. `workflow.py` is 5396 lines against a mark of 5400 (`file_size_ratchet_baseline/src/charlie_work/workflow.py.count`), so any step growing it before step 10 risks a ratchet failure.

**Options:** (a) Local first; the shell is proven on the smaller path and the PR path keeps its tested code until step 10. (b) PR path first; any shell defect hits every GitHub repo at once and the Local copy lives longer.

**Recommendation:** (a) Local path first, and treat step 10 as a coordinated landing: you hold or sequence any queued issue that edits `dispatch_reviews` while the step 10 PR is open. Confidence: high.

**Why:** A shell defect found on the Local path hurts only Local repos and is caught against a much smaller test surface, and a step 10 revert stays one PR. The cost is little real-world soak if few Local repos run Reviewers, so the step 3 parity table carries most of the evidence. The freeze is an operator scheduling action a Worker cannot enforce.

**Best case against:** Local-first soaks the shell on a path with possibly no production traffic, so the PR path still gets its first real exercise in the riskiest step, and the PR path's richer tests would catch shell defects sooner.

**Gates:** The order of steps 9 and 10; steps 1 to 8 are unaffected.

**If wrong:** a PR path regression ships in step 10 anyway, revertible as one PR.

**Only you know:** How many Local repos run Reviewers in production, and whether other queued issues edit `dispatch_reviews` in the planned window.

### RC-Q6. Retire redundant end-to-end tests later
**Decide:** Once the pure table tests cover them, may redundant end-to-end tests be retired under the `collect-gate-exempt` Escape hatch, and if so when.

**Today:** Retiring tests needs the operator-applied `collect-gate-exempt` PR label (`docs/RUNBOOK.md:82`, `:249-276`). The plan retires nothing, and design section 8 lists issue-regression files that stay unchanged (design `:279`).

**Options:** (a) Retire inside the migration steps; shrinks the suite sooner but hides whether an assertion was lost or moved. (b) Retire in separate PRs after step 18, one family per PR, each mapped to table rows; keeps the rewrite evidence intact. (c) Never retire; no coverage risk, a slower layered suite.

**Recommendation:** (b) Retire only in separate PRs after step 18, one test family per PR, each listing the table row that replaces every deleted assertion, and never the issue-regression files named in design section 8. Confidence: high.

**Why:** Deleting tests in the same PR as a no-behaviour-change rewrite removes the evidence that the rewrite preserved behaviour. After step 18 the table tests have run through every step, which is when redundancy can be judged. Cost: duplicate maintenance and suite time until then, plus one label action per retirement PR.

**Best case against:** Never retiring is cheaper and safer: the end-to-end tests are the only evidence tying table rows to real wiring, and the per-PR label action may simply never happen.

**Gates:** Nothing in steps 1 to 18; it governs only later work.

**If wrong:** a wrongly retired test is restorable from git history, with an unnoticed regression risk in between.

**Only you know:** Whether you will apply the label per PR; without it this is effectively "never retire".

### RC-Q7. Make the claim-write ownership guard a hard ratchet
**Decide:** The AST (abstract syntax tree) guard counting claim-key writes per file outside the new package is a hard ratchet from step 4, or advisory until step 18.

**Today:** There are 16 literal writes of `review_dispatch_status` in 6 modules (design section 2). The general file-size ratchet treats a stale-high mark as passing (`tests/test_file_size_ratchet.py:82`, `:480-483`) and pins only `workflow.py` tight (`:464`); the exact two-way precedent is `tests/test_harness_name_branch_ratchet.py`, where both +1 and -1 per file are violations (`:220`, `:222`).

**Options:** (a) Hard from step 4; a new claim write outside the package fails CI (continuous integration) unless the allowlist is raised in a visible diff. (b) Advisory until step 18; no friction for parallel work, but new literal writes can land during the migration.

**Recommendation:** (a) Hard from step 4, pinned exactly in both directions on the model of `tests/test_harness_name_branch_ratchet.py`; a raise needs an explicit allowlist edit citing an issue. Confidence: high.

**Why:** The plan exists to stop literal claim writes multiplying, and an advisory guard during a multi-week migration lets that happen while Workers land unrelated issues. Exact pinning makes each removal in steps 5 to 8 claim its tightening in the same PR. Cost: a Worker that needs a new claim transition, or incidentally removes one, must edit the allowlist.

**Best case against:** A lower-only but tolerant ratchet, like the general file-size rule, causes less friction for unrelated Workers who incidentally remove a claim write. The recommendation was amended to cite the harness-name ratchet as the precedent, since the file-size ratchet does not fail on a drop.

**Gates:** Step 4's test file.

**If wrong:** raising the allowlist or switching to advisory is a one-line edit.

### RC-Q8. Sequence against neighbouring launch and classification work
**Decide:** Which lands first and pays the rebase: this plan, the typed Reviewer launch request (16 keywords), or the dead-Reviewer classification work.

**Today:** Neither neighbour exists as code or design; the typed request appears only as a mention in `docs/design/2026-12-11-deepening-adapter-launch-phases.md:678` and `:730`. The 16-keyword launch call exists twice (`workflow.py` and `local_lanes.py:941-959`) and exists once after steps 9 and 10. Classification lives in the sweep's throttled branches (`src/charlie_work/stalled_review_reap.py:656-744`), which step 6 rewires.

**Options:** (a) This plan first; classification waits for step 6 and the typed request for step 10, each then a single-site edit. (b) Neighbours first; steps 9 and 10 move one value instead of 16 keywords, and step 6 rebases onto the classification change. (c) Interleave; each rebases once on the other.

**Recommendation:** (a) This plan first: no classification work before step 6, no typed request before step 10; steps 1 to 3 add tests only and land immediately. Confidence: medium.

**Why:** With nothing designed yet there is nothing to rebase against, and landing this plan first turns both neighbours into smaller edits. The adapter-launch design warns it edits the same Reviewer fixtures, which argues for strict order over interleaving. Cost: the neighbours wait until step 10, the slowest step.

**Best case against:** Typing the launch request first would make steps 9 and 10 move one value instead of 16 keywords, shrinking the riskiest diffs, and strict ordering does not remove the fixture conflicts already flagged.

**Gates:** When the neighbours may start; nothing in this plan waits on it.

**If wrong:** an urgent neighbour lands on today's code and steps 6, 9 and 10 rebase once, painful but bounded.

**Only you know:** Whether either neighbour already has an open issue, branch or Worker in flight, or a deadline that outranks this plan.

### RC-A1. Assign ADR numbers at merge time
**Decide:** Several December design docs each claim ADR-0011; decide who gets the number.

**Today:** `docs/adr/` ends at 0010. ADR-0011 is named by `docs/design/2026-12-11-deepening-git-probes.md:276`, `docs/design/2026-12-11-deepening-reconcile-readonly.md:300`, this design (`:309`, `:335`) and `docs/design/2026-12-11-deepening-survey.md:139`. Whichever lands second collides on the file name.

**Options:** (a) Assign at merge time; each doc says "next free ADR number". (b) Assign now by survey rank; a stalled plan leaves a gap.

**Recommendation:** (a) Assign at merge time and edit all four documents that name ADR-0011 to say "the next free ADR number". Confidence: high.

**Why:** The landing order cannot be fixed today, and a collision is caught at merge anyway. Cost: a one-line edit in four docs.

**Best case against:** Assigning by rank now stops Workers on parallel branches each writing 0011 and colliding at merge. The recommendation was amended to add the survey doc to the edit list.

**Gates:** The ADR file in step 9 of this plan and the ADR steps of the other designs; no code step.

**If wrong:** docs only; a renumber is a file rename plus references.

### RC-A2. Checkpoint after step 3 before approving the rest
**Decide:** Approve all 18 steps now, or approve steps 1 to 3 now and hold a go or no-go on step 4 onward once the parity table exists.

**Today:** Design section 11 (`:319-330`) gives a case for leaving the policy alone (each literal sits beside its incident comment, 49 test files assert raw keys, #2089 could be a ten-line fix), and steps 4 to 7, 9 and 10 have no mechanical certificate (`:285`). Steps 1 to 3 change no source.

**Options:** (a) Approve all 18 now; commits to the riskiest rewrites before their evidence exists. (b) Approve 1 to 3 plus the standalone fixes, then go or no-go; one extra decision and some calendar time. (c) Approve only step 3 and the standalone fixes; smallest blast radius, the duplication stays.

**Recommendation:** (b) Approve steps 1 to 3 and the standalone fixes (RC-A3) now; decide steps 4 onward after the parity table lands, judged on how many declared differences it needs and whether any is a defect. Confidence: medium.

**Why:** Steps 1 to 3 stand alone, and the table is the only evidence that distinguishes a few declared differences (go) from many undocumented ones (rethink). Cost: one more operator decision and possibly a week.

**Best case against:** The checkpoint adds time while the parity table alone cannot show whether steps 4 to 10 are worth their cost, since none of them has a mechanical certificate.

**Gates:** Steps 4 to 18.

**If wrong:** an unnecessary checkpoint costs a short delay; skipping it on a wrong plan makes steps 9 and 10 the expensive reverts.

**Only you know:** How much maintainer pain the duplicated claim code causes in practice (incidents since the Role chain landed).

### RC-A3. Fix two Local path defects now
**Decide:** Fix the ignored `max_local_review_processes` knob and the zero-launch `review_dispatch` Event now as standalone issues on today's code, instead of waiting for steps 15 and 17.

**Today:** `_local_dispatch_reviewers` never reads `review_dispatch.max_local_review_processes`, which `config.py:994-998` and `examples/orchestrator.config.local.yaml:90-92` document as the Local process bound (default 2); only the PR path applies it (`src/charlie_work/dispatch_selection.py:711-715`), so default Local concurrency is 3. The Local `review_dispatch` payload (`local_lanes.py:1034-1042`) makes the rollup store launched 0; besides `rollup_derive.py:139-147`, `src/charlie_work/experiment_report_scan.py:191-196` also reads `launched` and `failed`. `local_lanes.py` is 1590 lines against a mark of 1600.

**Options:** (a) Fix both now as two small PRs; the step 3 parity table then records them as converged. (b) Wait for steps 15 and 17; a documented knob stays inert and stored samples stay wrong until after step 10, which may never land if RC-A2 stops the plan.

**Recommendation:** (a) File and fix both now: clamp the process cap into the existing claim-based capacity check (see RC-D1), and add `launched` and `failed` (lists of PR numbers; Local `failed` holds dicts, so map to `pr`) and `quota_hit` to the Local payload with today's cadence (see RC-D2). Both PRs budget for the 1600 mark (net-neutral edit or an explicit mark raise), and step 13 then drops its `max_local_review_processes=0` override (RC-Q4). Confidence: high.

**Why:** Both are verified defects against documented behaviour or a live consumer, both fixes are additive, and neither needs the new package. Cost: default Local Reviewer concurrency drops from 3 to 2 (the documented value), and Local `review_samples` rows change; the extra `launched` key does not double count in the experiment report because it keeps the earliest timestamp per PR and the claim Event already names those PRs.

**Best case against:** The fixes are not as small as they look: `local_lanes.py` sits 10 lines under its file-size mark, so even a 20 line fix fails the ratchet unless it raises the mark or moves code out. The recommendation was amended to budget for that, name the second consumer, and prefer the cheaper claim-based clamp.

**Gates:** Should land before step 3 so the parity table records converged behaviour; otherwise step 3 declares them and steps 15 and 17 remove the declarations.

**If wrong:** each fix is one PR revertible alone; the cap is also undone by config (`max_local_review_processes: 0`).

**Only you know:** Whether any Local repo depends on running more than 2 Reviewers with the knob unset.

**Unblocks:** issue drafts `local-max-local-review-processes-ignored` (filed as issue 3362), `local-review-dispatch-event-zero-launches` (filed as issue 3363).

### RC-D1. Count basis for the Local process cap
**Decide:** When `max_local_review_processes` binds the Local path, decide whether it clamps against live Reviewer sessions (`sessions.live_reviews`, as `dispatch_reviews` does) or against the Local path's existing claim-field `in_flight` count.

**Today:** The Local scan counts pending and dispatched claims as `in_flight` and clamps with `capacity = max(0, cfg.max_concurrent_reviews - in_flight)` (`local_lanes.py:790-798`). The PR path feeds `_apply_local_review_cap` (`dispatch_selection.py:292-320`) with `sessions.live_reviews(reviews_dir, state_file)` (`src/charlie_work/host/sessions.py:55-60`). Step 13 later moves the Local in-flight basis to live Reviewers anyway.

**Options:** (a) Live count via `_apply_local_review_cap`; same rule as the PR path, but a second in-flight basis beside the claim count until step 13. (b) Claim-based clamp at `min(max_concurrent_reviews, max_local_review_processes)` with 0 meaning unlimited; no new live-session probe and one basis until step 13, but dead claims still occupy slots until the sweep frees them.

**Recommendation:** (b) Clamp the existing claim-based capacity check, and rewrite the drafted issue's Change section (written for (a)) accordingly. Confidence: medium.

**Why:** It is the smaller edit in a file 10 lines under its mark, keeps one in-flight basis until step 13 converges both, and reuses the count the Local scan already trusts. Cost: until step 13 the Local cap counts claims rather than live processes, so a claim whose Reviewer died blocks a slot until the stalled sweep reaps it, which runs earlier in the same Repo pass.

**Best case against:** The knob is documented as a per-host process bound and the PR path counts live processes, so (a) honours the contract literally and the drafted Change and acceptance test (which asserts `live_review_count` and `available_review_slots`) are already written for it.

**Gates:** The `local-max-local-review-processes-ignored` fix; step 13 retires the choice.

**If wrong:** the losing basis is a few lines in one PR, and step 13 replaces both.

**Unblocks:** `local-max-local-review-processes-ignored` (filed as issue 3362).

### RC-D2. Where to fix the zero-launch review_dispatch rollup
**Decide:** Fix the Local `review_dispatch` Event at the writer (add `launched`, `failed`, `quota_hit` to the payload), at the reader (rollup falls back to `pr_numbers` for local Events), or by excluding local Events from `review_samples`.

**Today:** `local_lanes.py:1034-1042` writes `{pr_numbers, local: True}` only on passes that launched a Reviewer; `rollup_derive._review_dispatch` (`rollup_derive.py:139-149`) always derives one `review_samples` row and reads counts from keys this payload lacks, so every Local launch is stored as launched 0. No dashboard metric reads those columns today (`src/charlie_work/dashboard/metrics_capacity.py` reads only `live_reviews` and `review_limit`).

**Options:** (a) Writer; real `launched`, `failed` and `quota_hit` for Local repos with no reader change. (b) Reader; `launched` becomes right but `failed` and `quota_hit` stay 0 for Local repos. (c) Exclude; Local repos vanish from `review_samples` and from the instrumented check for the reviewers gauges.

**Recommendation:** (a) Add the three keys at the writer in the PR path's shapes, keep the emit-only-when-launched cadence and the existing keys. Confidence: high.

**Why:** It is the only option that makes all three columns true, it is additive so existing readers ignore it, and it is what RC-A3 and RC-Q4 step 17 already assume. Cost: the Event payload grows, and the experiment report gains a later timestamp for PRs the claim Event already named, which it discards.

**Best case against:** A reader-side fallback touches no orchestrator code and no file near its size mark, which matters with `local_lanes.py` at 1590 of 1600.

**Gates:** The `local-review-dispatch-event-zero-launches` fix.

**If wrong:** each option is a few lines in one file and reverts alone.

**Unblocks:** `local-review-dispatch-event-zero-launches` (filed as issue 3363).
