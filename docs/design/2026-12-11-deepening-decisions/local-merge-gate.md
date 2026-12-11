# Open decisions: Local merge gate

Part of the [decision register](README.md). Design: [`../2026-12-11-deepening-local-merge-gate.md`](../2026-12-11-deepening-local-merge-gate.md).

Status on 2026-12-11: the Operator approved the recommendation on every entry in this file, so each "Recommendation" line is the decision. The defect issues for the entries listed in section 2 of the README are filed. The text below is as written at review time, so a mention of a drafted issue means the issue now named on the entry's Unblocks line.

The design (`docs/design/2026-12-11-deepening-local-merge-gate.md`) restructures the Local path merge gate into a gather, decide and apply package: a claim codec, a pure `decide_claim`, a gather step, and in steps 9 to 12 the launch chain, settle half and walk moved out of `OrchestratorApp`. Along the way it fixes a confirmed defect: orphan and resync relaunches reset each other's counter, so an alternating gate episode relaunches the full suite without bound and never reaches the Operator queue. Seventeen decisions follow: thirteen open questions from the doc (Q), three added decisions (A) and one choice raised by a drafted issue (D).

### LMG-Q1. Per-kind relaunch caps or one combined cap
**Decide:** After the counter fix, keep the three per-kind caps (3 orphan, 3 resync, 2 infra relaunches per gate episode) or add one combined relaunch bound per episode.

**Today:** The caps are `LOCAL_SUITE_GATE_MAX_RESYNCS`/`MAX_ORPHANS` = 3 (`src/charlie_work/orchestration/local_merge_gate.py:106-107`) and `LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES` = 2 (`src/charlie_work/local_gate_infra.py:41`); each check is count + 1 > max (`local_merge_gate.py:606-608`, `:655-657`). Once all three counters are carried, the worst case is 8 relaunches, at most 9 suite runs; the doc's "eight full suite runs" (doc :402) is off by one. `charlie unescalate` pops every `UNESCALATE_PR_RESET_FIELDS` entry regardless of reason (`state_operator_commands.py:618-621`); the per-reason map at `unescalate_reset_fields.py:402` drives only the automatic de-escalation sweep (`state_mechanical.py:431`).

**Options:** (a) keep 3 + 3 + 2: no new key, each cap keeps its own Escalation reason, worst case 9 runs; (b) combined cap derived from the sum of the three counters: no new key, but a new detail string and a change to when today's per-kind Escalations fire; (c) combined cap stored as a new episode counter: adds a record key that old and new code must both read across a self-deploy.

**Recommendation:** (a) Keep the per-kind caps in the counter fix and correct the doc to "8 relaunches, at most 9 suite runs". Revisit a derived sum cap, escalating as `local_merge_error`, only if events.db shows alternating episodes. Confidence: medium.

**Why:** Per-kind caps are the smallest change, and existing tests pin each cap's own reason (`tests/test_local_merge_gate_async.py:532`, `:630`; `tests/test_local_gate_infra.py:281`). Today the episode is unbounded, so any option is a large gain. The cost: a pathological repo can burn up to 9 suite runs per episode, each up to the derived timeout clamp (10800 s ceiling), before an Escalation.

**Best case against:** The reset-precision argument for per-kind caps is weak, because unescalate ignores the reason map and the sweep probably never clears a Local path Escalation; a derived sum cap loses nothing and bounds the suite-hours an Operator actually cares about.

**Gates:** Only the step that carries the counters (LMG-A1, or doc step 5).

**If wrong:** Extra suite-hours on a rare repo; a derived sum cap is a decide-only follow-up with no on-disk change.

**Only you know:** Typical full-suite duration on your Local path repos and how many suite-hours per PR (pull request) you tolerate before an Escalation.

**Unblocks:** `gate-relaunch-counters-reset-on-alternation` (filed as issue 3365).

### LMG-Q2. Remaining counter resets: close here or file separately
**Decide:** Three routes still zero the counters after the fix (a relaunch whose worktree attach fails, a stale green pairing relaunched as new, a crash between claim clear and the relaunch's claim write). Close them in this work, or pin them and file separate issues.

**Today:** Any launch from an unclaimed record takes `reason="new"` (`local_merge_gate.py:322-330`), which writes 0 to all three counters through the defaults at `:766-768`. The orphan and resync paths clear the claim first (`:607`, `:656`); if `ensure_branch_worktree` then returns None, the launch returns with only `entry["outcome"] = "error"` (`:801-805`), no Event and no Escalation. A stale green pairing is cleared around `:262-270` and falls through to the new launch; only the merged edge resets a counter on purpose, and only infra (`local_gate_finalize.py:188`).

**Options:** (a) pin all three in step 1 and file separately: the counter fix stays single-purpose; (b) close them here by making new launches carry counters and resetting only at episode-terminal edges: a second behaviour change touching several write sites.

**Recommendation:** (a) Pin in step 1 and file two issues: (i) counters reset only at episode-terminal edges, naming the stale pairing for the cheap form (relaunch it as `reason="resync"` with `resync_count + 1`) and requiring a reset at every terminal edge, including the de-escalation sweep if it can ever clear a Local path Escalation; (ii) the silent attach failure gets an Event and a bound. Confidence: high.

**Why:** Closing the resets redefines when a gate episode ends, which touches finalize, landed, Rework and Escalation write sites the doc keeps out of scope, and the Operator should be able to decline it on its own. The stale pairing is really a resync reached through a deferral, so counting it as one is a one-call-site change. Issue (i) should also note that adopt rebuilds the claim with pre-bump counters (`local_merge_gate.py:484-489`), losing one increment on a crash between spawn and claim write. The cost: until (i) lands these routes can still relaunch without bound.

**Best case against:** The stale pairing reset is not rare; a repo whose fast-forward merge keeps deferring while the base keeps moving relaunches without bound even after LMG-A1 (`test_ff_deferral_then_base_moves_relaunches_suite`, `tests/test_local_merge_gate_async.py:754`, pins the relaunch but not the counters). The recommendation was amended to scope issue (i) around that cheap form.

**Gates:** Nothing; the pins go in step 1, issue (i) lands after LMG-A1 and with LMG-Q3.

**If wrong:** Unbounded relaunches continue on these paths until issue (i) lands; nothing is irreversible.

**Only you know:** Whether worktree attach failures happen on your Local path repos (for example a Windows junction or locked path); if so, raise issue (ii).

**Unblocks:** `gate-counters-reset-after-attach-failure` (filed as issue 3364).

### LMG-Q3. Unescalate also resets resync and orphan counters
**Decide:** Add `local_suite_resync_count` and `local_suite_orphan_count` to `UNESCALATE_PR_RESET_FIELDS`, as `local_suite_infra_relaunch_count` already is.

**Today:** Only the infra counter is listed (`src/charlie_work/unescalate_reset_fields.py:83`); unescalate pops every listed field (`state_operator_commands.py:618-621`). Unescalate does not void a still-valid approved Verdict on the Local path (`:609-610` exclude it; `state_unescalate_local_park.py:129-130` re-enter the record as approved), and the next launch is `reason="new"` only because the escalating paths cleared the claim (`local_merge_gate.py:607`, `:656`). So today the counters reach 0 by that accident, not by the reset list.

**Options:** (a) add both counters: two lines, required once a new launch carries counters; (b) leave them out: correct today, silently wrong after LMG-Q2 issue (i); (c) also add a `local_merge_error` entry to the reason map: wrong, because that reason also covers a missing test command, a base sync failure and a spawn failure.

**Recommendation:** (a) Add both counters in the LMG-A1 PR; do not add a `local_merge_error` entry to `REWORK_BUDGET_RESET_BY_ESCALATION_REASON`. Confidence: high.

**Why:** The Operator's re-arm-with-fresh-budget promise should not depend on the new-launch accident. Every read is `int(x or 0)`, so popping is safe, and no test pins the list's exact contents (`test_fix_unescalate.py:143-154` checks only that the map is a subset). Cost: two lines.

**Best case against:** It is pure insurance today and could be deferred to LMG-Q2 issue (i).

**Gates:** Lands with the counter fix (LMG-A1).

**If wrong:** Nothing material; a two-line deletion reverses it.

**Unblocks:** `gate-relaunch-counters-reset-on-alternation` (filed as issue 3365) (its Change omits these two entries; add them).

### LMG-Q4. Redesign end state: how far to go
**Decide:** Take the full end state (steps 1 to 12, gate in one `local_gate/` package with app facades), or stop earlier.

**Today:** The defect is fixed by LMG-A1 or step 5. The doc's own risk section names steps 7 to 11, not only 9 to 11, as crash-ordering rewrites with no AST-equivalence cover (doc :386); step 7 rewrites the timeout and orphan paths (`local_merge_gate.py:541-560`), step 8 deletes `_local_gate_resolve_result` and the infra relaunch. The gate walk's only external caller is `local_lanes.py:161`, and `local_merge_gate.py` is 978 lines against a 1000-line mark.

**Options:** (a) full end state, steps 1 to 12: one module, 19 members removed, but five rewrites of crash-ordering code with no mechanical cover; (b) stop after step 8: pure decide and gather, poll rewritten; (c) LMG-A1 plus steps 1 to 6, with steps 7 and 8 as a later go or no-go: defect and abort streak fixed, no poll rewrite yet.

**Recommendation:** (c) Approve LMG-A1 and steps 1 to 6 now. Rewrite the seven slow tests right after step 1. Decide steps 7 and 8 after step 1's crash-window pins are green; defer steps 9 to 11. Confidence: medium.

**Why:** The defect fix, the abort streak and the test speed-up are all available without rewriting the poll. The slow-test rewrite needs only step 1's scrubbing fake launch and the existing `fake_host` fixture (`tests/conftest.py:704-721`), not decide. Steps 7 and 8 carry the same risk class as 9 to 11, so judge them on evidence. The cost: the gate stays spread across files with about 17 `OrchestratorApp` members, and the forwarding wrappers stay, so the scanner gap (LMG-A2 item 2) must be fixed in the scanner.

**Best case against:** The original recommendation was steps 1 to 8; it was amended to stop at 6 because steps 7 and 8 are themselves uncovered crash-ordering rewrites and their stated payoff (fast bound tests) does not need decide.

**Gates:** Steps 7 to 11 and the module-deletion bookkeeping.

**If wrong:** Deferred steps can be picked up later on the same plan with no rework; taking a wrong full end state risks a Local path crash-ordering regression that stays hidden until a real crash.

**Only you know:** How many repos run on the Local path, and whether Operator scripts outside the repo call `app._local_gate_*` members (none exist in the tree).

### LMG-Q5. Module deletions versus the collect-only gate
**Decide:** When a step deletes an orchestration module and parametrized test leaves disappear, handle it with retired skipped ids (doc step 2) or with the `collect-gate-exempt` Escape hatch label on each such PR.

**Today:** Three per-path scans parametrize over source files: `tests/test_host_ports_guard.py:195`, `:278` (already skips modules in `_RETIRED_LIVENESS_MODULES`, `:57`) and `tests/test_sink_statuses_no_literal_pair.py:57-67` (no retired list). The label waives the whole enforced verdict for the PR (`src/charlie_work/collect_only_gate.py:146-165`). The guard docstring cites a `_RETIRED_MODULES` list that does not exist (`tests/test_host_ports_guard.py:26-28`, `:55-56`).

**Options:** (a) retired skipped ids: fail-closed on every other leaf, no Operator action, three permanent skipped leaves per deleted module; (b) label per PR: no cruft, but an Operator action plus rerun, and it waives a real leaf loss in the same PR; (c) batch deletions into one labelled PR: fewer actions, breaks one Worker, one PR.

**Recommendation:** (a) Use retired skipped ids, do not batch, and fix the stale `_RETIRED_MODULES` mentions in the same PR. Confidence: high.

**Why:** It follows the documented convention, keeps the gate fail-closed, and needs no Operator time. Cost: three skipped leaves per deleted module; under LMG-Q4 step 8 may never run, so step 2 may stay cheap groundwork.

**Best case against:** For one deletion, a single label is less permanent than three skipped leaves forever, and the gate still prints every waived finding (`collect_only_gate.py:160-164`).

**Gates:** Step 2 precedes any module-deleting step (8, and 9 and 10 if approved).

**If wrong:** A few cosmetic skipped leaves, removable in one later labelled cleanup PR.

### LMG-Q6. Rewrite seven slow tests onto fakes
**Decide:** Rewrite seven slow real-process tests onto seeded claims and the fake Host port, and name which real-process tests must stay real.

**Today:** `tests/test_local_merge_gate_async.py` has 20 tests; the four targets are `:491`, `:538`, `:576`, `:602`. `tests/test_local_gate_infra.py` has five real integration tests (`:198`, `:225`, `:241`, `:262`, `:281`), of which the doc rewrites three, so 18 real-process tests remain (the doc says 16). The gate already reads `self.host.probe` and `self.host.clock` (`local_merge_gate.py:540-542`).

**Options:** (a) rewrite the seven, keep 18 real: faster deterministic bound tests, real process semantics still covered; (b) rewrite more, such as the deferral tests: faster, more ordering coverage on fakes; (c) rewrite none: slow, POSIX-flaky bound tests stay.

**Recommendation:** (a) Rewrite the seven with leaf names kept and keep the other 18 real, including the tree kill (`:461`), abort (`:631`), restart-mid-suite (`:371`), pid-file adoption (`:399`), deferral (`:336`), launch (`:156`), host-load attribution (`:656`), log capture (`:691`) and slot env (`:182`). Land the direct scrub test in `tests/test_local_suite_runner.py` before rewriting `:538`, and schedule the rewrite after step 1, not step 8. Confidence: high.

**Why:** The seven assert counters, bounds and head matching, which need no real process. The nine named tests cover what only a real process shows: non-blocking Popen, tree kill, pid-file adoption and slot env. Cost: the orphan path loses its only real-process test.

**Best case against:** `:538` is the only test proving a real launch scrubs a stale result before spawning; rewriting it onto a fake whose scrub copies `local_suite_runner.py:224-225` makes it self-referential. The recommendation was amended to require the direct scrub test first and to move the rewrite to after step 1.

**Gates:** The test half of step 12, moved to after step 1.

**If wrong:** An orphan-path interleaving regression shows only in production; restoring a real test is cheap because leaf names are kept.

### LMG-Q7. Suite launch as a new Host port
**Decide:** Make the suite launch a new Host port (Real and Fake), and if so, whether its Real catches every exception as ADR-0009 (architecture decision record 0009) does for the Reviewer launch.

**Today:** `local_suite_runner.launch_suite_gate` uses Popen, never waits, returns errors as values, but catches only OSError (`src/charlie_work/local_suite_runner.py:244-245`). A non-OSError raise would propagate out of `_local_merge_approved` and skip the Rework dispatch in the same Lane call (`local_lanes.py:160-166`). The house rule creates a seam only where tests patch (`merge_path/ports.py:10-13`), and there is one production caller.

**Options:** (a) no new port: CONTEXT.md unchanged, tests keep patching the module function; (b) new port whose Real catches everything: ADR-0009-consistent, but a port with one caller; (c) new port whose Real re-raises non-OSError: contrary to ADR-0009.

**Recommendation:** (a) No new port now. If one is added later, its Real catches every exception and its Fake scrubs result, pid file and stderr log. Do not widen the `except` in `launch_suite_gate` without evidence of a realistic non-OSError raise. Confidence: high.

**Why:** Patching the module function already serves the step 1 journal. Widening the `except` blindly would mask programming errors in `gate_runner_argv`. Cost: the suite launch stays the one launch not behind a Host port.

**Best case against:** Widening the `except` to Exception is a one-line, ADR-0009-consistent fix that needs no port and keeps one launcher bug from skipping the Rework dispatch.

**Gates:** Nothing.

**If wrong:** Low; a port can be added later without touching on-disk state.

### LMG-Q8. Glossary terms for the merge gate
**Decide:** Add local merge gate, gate claim, gate episode, relaunch counters and green pairing to CONTEXT.md.

**Today:** None is a CONTEXT.md term ("episode" appears only in the harness auth block, `CONTEXT.md:97`). The code already says "gate claim" (`local_merge_gate.py:127`), "per gate episode" (`local_gate_infra.py:40`) and "green pairing" (`local_gate_finalize.py:8`), and "claim" is already a live Operator concept (`charlie claim`, `state_operator_commands.py:51-52`).

**Options:** (a) five entries: complete, two only meaningful inside the gate; (b) three entries (Local merge gate, Gate claim, Gate episode) with the other two defined inside the first: same precision, smaller glossary; (c) none: PR text keeps drifting.

**Recommendation:** (b) Add three entries, with `_Avoid_: full-suite gate, merge-gate suite` on Local merge gate, as a docs-only PR in parallel with LMG-A1, not a blocker. Confidence: medium.

**Why:** LMG-Q1 to Q3 all turn on when a gate episode ends, and "claim" needs the qualifier. Cost: three entries to maintain.

**Best case against:** Gate episode carries most of the value, and a docs PR ahead of a defect fix adds a step to the critical path.

**Gates:** Nothing.

**If wrong:** Cosmetic; rename in a later docs PR.

### LMG-Q9. Gate Escalation routing and the dead merge_alert argument
**Decide:** File the gate's Escalation routing through `_escalate_issue(pr_number=...)` and the "lost" `merge_alert` detail as issues, and in what shape.

**Today:** `_local_merge_error_escalate` hand-writes the PR record half and calls `_escalate_issue` without `pr_number`, passing `issue_extra={"merge_alert": detail}` (`local_merge_gate.py:942-959`). `_escalate_issue` deliberately forces `merge_alert = "OK"` after the extras (`escalation.py:399-406`, documented at `:317-322`), because `merge_alert` is a health latch diffed by the attention digest (`reap_loop.py:679-702`). The detail survives, truncated, in the `local_merge_failed` Event (`:960-970`); the sibling `local_merge_rework.py:163-174` already uses `pr_number=`.

**Options:** (a) file both as the doc frames them (route, and restore the detail into `merge_alert`); (b) one issue: route through `pr_number=`, deleting the dead argument as its first acceptance criterion; (c) two issues, deletion first, routing held behind it with the Dependency gate; (d) do not file, fold into steps 10 and 11.

**Recommendation:** (b) File one issue: route through `_escalate_issue(pr_number=..., pr_extra=...)`, keep the issue #750 status guard, delete `issue_extra={"merge_alert": detail}`, put no free text into `merge_alert`, and declare that the PR record gains `escalation_reasons_seen`, `number` and `issue_number`. Confidence: high.

**Why:** Both changes edit the same 18 lines, so two issues would conflict or produce a throwaway two-token PR. Putting free text in `merge_alert` would make the digest report a spurious transition. The readers of PR `escalation_reasons_seen` key on lane-specific reasons (`state_rework_routing.py:316-321`, `state_stale_checks.py:283`), so no live consumer changes; the gain is consistency.

**Best case against:** Two separate issues let each change be accepted alone; the recommendation was amended from two issues to one because they edit the same function.

**Gates:** Nothing; under the full end state it should land before step 10.

**If wrong:** Low; one small self-contained PR.

**Only you know:** Whether you want the Escalation detail on the issue record as a new field, rather than only in events.db (default: no).

### LMG-Q10. ADR for the gate package and frozen keys
**Decide:** Write an ADR for the gather, decide and apply shape, carried counters and frozen claim keys.

**Today:** There are ten ADRs (`docs/adr/0001` to `0010`); none covers `merge_path/`'s identical shape. The claim keys (`local_merge_gate.py:88-97`) are read by new code after a self-deploy, and adopt rebuilds a claim from the pid file (`:454-493`). Step 7 adds a key-shape test pinning the exact key sets.

**Options:** (a) ADR now; (b) no ADR now, rationale in the codec docstring and the key-shape test's failure message, ADR only if steps 9 to 11 are approved; (c) a narrow ADR for frozen keys only.

**Recommendation:** (b) No ADR now. Put the cross-version rationale in the codec docstring and in the key-shape test's failure message; write an ADR with step 9 if steps 9 to 11 are approved. Confidence: medium.

**Why:** A failing test with a clear message reaches the Worker who renames a key, which an ADR may not. Under LMG-Q4 no structural decision is made now. Cost: the rationale lives in code, not in `docs/adr/`.

**Best case against:** Frozen keys are the same hazard class as ADR-0004 and the label-string invariant, and a test catches a rename without telling a Worker why it is wrong.

**Gates:** Nothing under LMG-Q4.

**If wrong:** Low; an ADR can be written retroactively.

### LMG-Q11. Register the result-reused Event kind at info
**Decide:** Register the Event kind `local_merge_gate_result_reused` at level info now.

**Today:** It is emitted through the `_local_gate_event` wrapper with no level (`local_gate_result_reuse.py:42-54`) and has no file in `src/charlie_work/event_levels/`, so `log_event` stores it at info and warns "Unknown event kind" once per process (`instrumentation.py:743-753`). Siblings `local_suite_launched` and `local_suite_ok` are info.

**Options:** (a) info now: matches what is stored and its siblings; (b) warning: flags a routine success; (c) wait for step 9: the warning stays, forever if step 9 never lands.

**Recommendation:** (a) Add `src/charlie_work/event_levels/local_merge_gate_result_reused.level` at info as its own small issue, before or with the scanner fix (LMG-A2 item 2). Confidence: high.

**Why:** A reused result is an avoided suite run, a routine outcome. It changes no stored level and does not trip `test_event_level_registry.py:43-61`. Cost: one file.

**Best case against:** The scanner fix will force it anyway, so it could wait.

**Gates:** The scanner coverage fix (LMG-A2 item 2) fails without it.

**If wrong:** Trivial; a one-line edit.

### LMG-Q12. Sequencing against other Local path work
**Decide:** Order this work against the other designs touching the same files, and whether to hold the gate files quiet during rewrite steps.

**Today:** The gate walk's only external caller is `local_lanes.py:161` (landed short-circuit at `:385`); reviewer-claim rewrites `local_lanes.py:867-1049`, which gate steps 1 to 8 do not edit. The state.json transaction helper would rewrite the gate's lock blocks (`local_merge_gate.py:363-406`, `:933-978`). The git-probes design step 10 changes `branch_head_sha` (git-probes doc :283), which the gate calls at `local_merge_gate.py:841` and in the walk.

**Options:** (a) gate fix first, reviewer-claim in parallel, transaction helper held, quiet window only if steps 7 and 8 run; (b) reviewer-claim first: delays a confirmed fix for no file-conflict reason; (c) transaction helper first: rewrites lock blocks before characterization pins exist.

**Recommendation:** (a) Land LMG-A1, then steps 1 to 6, with reviewer-claim in parallel. Hold the transaction helper until gate work stops. Apply a Dependency gate quiet window over `orchestration/local_merge_gate.py`, `orchestration/local_gate_*.py`, `local_landed_finalize.py`, `local_merge_rework.py`, `tests/_local_gate_async_fixtures.py` and `tests/test_local_merge_gate_async.py` only if steps 7 and 8 are approved. Sequence git-probes step 10 after step 1's pins. Confidence: medium.

**Why:** The counter fix is a confirmed defect with a tiny diff; the transaction helper is the only candidate rewriting the same lock blocks. Sequencing git-probes after the pins makes any change in head reading show up against them. Cost: other gate-file work waits during steps 7 and 8, roughly two Worker PRs.

**Best case against:** The quiet window was tied to steps 7 and 8, which LMG-Q4 now makes conditional, and the git-probes change was missed; the recommendation was amended for both.

**Gates:** When steps 7 and 8 may start.

**If wrong:** Merge conflicts and rebased pins; recoverable but costly in Worker cycles.

**Only you know:** Which other Local path issues are already queued or in progress on the listed files.

### LMG-Q13. Linux supervisor support and unreaped runners
**Decide:** Treat POSIX (Portable Operating System Interface: Linux and macOS) as a supported supervisor platform, given that an exited but unreaped suite runner reads as alive.

**Today:** POSIX `is_pid_alive` is `os.kill(pid, 0)` plus a start-time match, both true for a zombie (`src/charlie_work/process_utils.py:377-401`). The fixture `_wait_pid_dead` loops without spawning, so it never reaps (`tests/_local_gate_async_fixtures.py:165-172`); `tests/test_local_merge_gate_result_reuse.py` gives 8 failed and 1 error on Linux. CI (continuous integration) test shards run on windows-latest (`.github/workflows/ci.yml:179`). Only `scripts/fleet-pass.sh:2-3` describes a Linux supervisor; the RUNBOOK cron lines (`docs/RUNBOOK.md:968`, `:1501`) are for short-lived `charlie bash-rats` runs.

**Options:** (a) supported; fix the fixture to reap, leave `is_pid_alive` alone; (b) supported, and make `is_pid_alive` treat a zombie as dead: a wide change to a shared liveness primitive with a fail-open contract; (c) Windows-only: contradicts `fleet-pass.sh`.

**Recommendation:** (a) Treat POSIX as supported. File a separate issue, landed before step 1, making `_wait_pid_dead` reap with `os.waitpid(pid, os.WNOHANG)` (ignoring ChildProcessError) before probing. Leave `is_pid_alive` unchanged. Confidence: medium.

**Why:** In production the walk runs git subprocesses before probing (for example `branch_head_sha`, `local_merge_gate.py:208`), and CPython reaps dropped Popen children at the next spawn, so a long-lived supervisor should see at most a one-pass delay (inferred, not observed). The real damage is deterministic test failures for Workers on Linux, in the fixture step 1 builds on. Cost: production zombie handling rests on that inference.

**Best case against:** The RUNBOOK evidence for a Linux supervisor is weaker than it looks, since those lines describe short-lived cron runs whose orphans init reaps; only `fleet-pass.sh` supports the claim.

**Gates:** The fixture fix precedes step 1.

**If wrong:** A delayed orphan detection, not a wrong merge, because the result file is read before liveness.

**Only you know:** Which OS your production supervisor runs on, and whether any Worker hosts run Linux.

### LMG-A1. Ship the counter fix now, standalone
**Decide:** Fix the counter defect now as a minimal standalone PR, independent of accepting the redesign, rather than after doc steps 1 to 4.

**Today:** The orphan relaunch omits `resync_count` (`local_merge_gate.py:618-627`) and the resync relaunch omits `orphan_count` (`:667-676`); `_local_gate_launch` defaults both to 0 (`:766-768`), while the infra relaunch carries all three with a comment saying why (`local_gate_infra_relaunch.py:70-75`). Reproduced: 9 alternating cycles (18 relaunches) left the record approved, never escalated. The reuse hit also settles against the pre-launch record (`local_gate_result_reuse.py:57-63`).

**Options:** (a) minimal PR now: two keyword arguments plus tests, later steps become pure refactors; (b) doc order: the fix waits behind steps 1 to 4.

**Recommendation:** (a) Ship it now: carry `resync_count` and `orphan_count` at the two relaunches, pass the launch's counters into the reuse settle, add the two LMG-Q3 reset fields. Put the alternation and cap-reaching tests in a new test file, patch `launch_suite_gate` with a fake that scrubs result, pid file and stderr log as `local_suite_runner.py:224-225` does (step 1's journal reuses it), and keep the source diff under the 22 lines left before the 1000-line mark. Confidence: high.

**Why:** It closes a confirmed unbounded relaunch in about 10 source lines and takes the only behaviour change out of the refactor sequence. The existing bound tests (`:491`, `:602`) drive one kind only and keep passing. Cost: Escalations that never fired before will fire on deploy day (intended), and step 1's alternation pin is written against fixed behaviour. The drafted issue's Change lacks the reuse-settle carry and the LMG-Q3 fields and adds removal of the counter defaults (doc step 4); amend it before dispatch.

**Best case against:** A "fake_host" test still spawns real suites unless `launch_suite_gate` is patched, so LMG-A1 must build the scrubbing fake that step 1 was going to build, risking two divergent fakes, and `tests/test_local_merge_gate_async.py` (780 lines) must not grow. The recommendation was amended with those three conditions.

**Gates:** Precedes doc step 1; LMG-Q1 and LMG-Q3 set its contents.

**If wrong:** Low; a few-line revert.

**Unblocks:** `gate-relaunch-counters-reset-on-alternation` (filed as issue 3365).

### LMG-A2. File the side defects as separate issues
**Decide:** Which defects found alongside the design to file now as one-PR issues, and in what order.

**Today:** Confirmed in code: (1) `local_merge_gate_result_reused` is unregistered (LMG-Q11); (2) the kind scanner's `_WRAPPER_FUNCS` is `{"_route_to_rework"}` (`tests/_instrumentation_kind_scanner.py:61`) although its allow-list claims gate call sites are scanned (`:611-631`); (3) the POSIX fixture (LMG-Q13); (4) the silent attach failure (LMG-Q2); (5) resets on unclaimed launches (LMG-Q2); (6) the dead `merge_alert` argument and (7) the hand-written PR half (LMG-Q9); (8) stale `_RETIRED_MODULES` mentions (LMG-Q5). Adding `_local_gate_event` to the scanner alone also flags `local_suite_infra_relaunched`, emitted with an explicit `level="warning"` (`local_gate_infra_relaunch.py:51-61`), because wrapper call sites skip the explicit-level exemption (`_instrumentation_kind_scanner.py:412-436`).

**Options:** (a) file all now; (b) file only those the plan does not absorb; (c) file none until the design is accepted.

**Recommendation:** (a) File in this order: LMG-A1; (3) fixture reap; (1) level file; (2) scanner coverage of `_local_gate_event`, honouring an explicit `level=` at wrapper calls (or registering `local_suite_infra_relaunched`) and correcting the `_local_gate_update` reason text, held behind (1) with the Dependency gate; (4) attach failure; (7) with (6) folded in as its first acceptance criterion; (8); (5) after LMG-A1 and LMG-Q3, scoped as in LMG-Q2. Confidence: high.

**Why:** Each is confirmed and small, none depends on the redesign, and under LMG-Q4 the wrappers are never deleted, so (2) would otherwise stay open. Separate issues let the Operator accept or decline each behaviour change. Cost: eight small issues in the queue.

**Best case against:** Item (2) as first scoped breaks the build (`test_event_kind_registry_exhaustive`, `test_every_emitted_kind_is_rollup_classified`), and `_local_gate_update` cannot join `_WRAPPER_FUNCS` because its kind sits inside an event tuple; items (6) and (7) edit the same lines. The recommendation was amended for both.

**Gates:** (3) and LMG-A1 precede doc step 1; the rest are independent.

**If wrong:** Low; small issues in the queue.

### LMG-A3. Correct the design doc before acceptance
**Decide:** Amend the design doc's factual slips before the first Worker issue is cut from it.

**Today:** (a) "eight full suite runs" (doc :402) is 8 relaunches and at most 9 runs; (b) "sixteen" real-process tests (doc :386 and :407) is 18; (c) the side finding (doc :394) says the `merge_alert` detail is lost, but `merge_alert` is a health latch `_escalate_issue` forces to "OK" (`escalation.py:395-406`); (d) step 9's level file (doc :356) is a fix for a kind unregistered today that the scanner never covered.

**Options:** (a) amend in a docs-only PR before acceptance; (b) accept as is and correct numbers per issue.

**Recommendation:** (a) Amend once with the four corrections, and in the same edit record your LMG-Q4 and LMG-A1 decisions and the explicit-level scope for the scanner fix. Confidence: high.

**Why:** Workers copy the doc's numbers into tests and PR text, so a wrong count becomes a wrong assertion. Folding the decisions in keeps it to one docs PR. Cost: one small docs PR.

**Best case against:** The doc is about to be reshaped by LMG-Q4 and LMG-A1, so an early amendment needs a second one; amending after the decisions avoids that.

**Gates:** The first Worker issue cut from the doc.

**If wrong:** Nothing material.

### LMG-D1. Attach failure on relaunch: escalate or carry counters
**Decide:** When a gate relaunch cannot attach a worktree, escalate with `local_merge_error` (ending the episode like every other launch failure), or keep it a silent per-pass retry and make `reason="new"` launches carry the record's counters, resetting them only at terminal resolutions and `charlie unescalate`.

**Today:** In `_local_gate_launch`, `ensure_branch_worktree` returning None sets `entry["outcome"] = "error"` and returns False (`local_merge_gate.py:801-805`), with no Event, no Escalation and no counter write; every other launch failure (no test command, base sync failure, spawn failure) calls `_local_merge_error_escalate`. The relaunch already cleared the claim (`:607`), so the next pass launches `reason="new"` with counters at 0 (`:322-330`). `ensure_branch_worktree` also returns None when `git worktree list` fails, because `list_worktrees` returns `[]` on a git failure (`worktree.py:4975-4986`); the failure shows only as an `error` entry in the Repo pass `merges` list (`local_lanes.py:161-176`).

**Options:** (a) escalate on relaunch only (`reason != "new"`): a few lines, episode ends terminally, first-launch transients still retry; (b) escalate on every launch: one transient git failure escalates an approved record; (c) silent retry with counters carried and reset only at terminal edges: also closes the stale pairing and crash-window resets, but touches every terminal resolution site and a missed site escalates a new episode early.

**Recommendation:** (a) Escalate only when the attach fails on a relaunch, with the default reason `local_merge_error`; keep a first-launch attach failure as a retry. Confidence: medium.

**Why:** It closes this reset route in a few lines, makes the failure visible as an Escalation with a `local_merge_failed` Event, and does not depend on LMG-Q2 issue (i). Cost: a single transient `git worktree` failure on a relaunch now escalates to the Operator queue, and a first-launch attach failure still leaves no Event.

**Best case against:** Option (c) fixes the root cause shared by all three reset routes at once, and escalating on one git hiccup puts a mechanical blip in front of a person.

**Gates:** Nothing in the migration; it is a standalone fix.

**If wrong:** New `local_merge_error` Escalations on transient failures; a few-line revert, and LMG-Q2 issue (i) can supersede it.

**Only you know:** How often `git worktree add` or `list` fails transiently on your Local path hosts (timeouts, locked worktree registry).

**Unblocks:** `gate-counters-reset-after-attach-failure` (filed as issue 3364).
