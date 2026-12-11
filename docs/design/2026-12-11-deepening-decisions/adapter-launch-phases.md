# Open decisions: Adapter launch phases

Part of the [decision register](README.md). Design: [`../2026-12-11-deepening-adapter-launch-phases.md`](../2026-12-11-deepening-adapter-launch-phases.md).

Status on 2026-12-11: the Operator approved the recommendation on every entry in this file, so each "Recommendation" line is the decision. The defect issues for the entries listed in section 2 of the README are filed. The text below is as written at review time, so a mention of a drafted issue means the issue now named on the entry's Unblocks line.

The design (docs/design/2026-12-11-deepening-adapter-launch-phases.md) extracts the three blocks that `claude_code.launch_claude_worker`, `devin_shell.launch_devin_session` and `devin_review_resume` duplicate (checkout preparation and its failure mapping, the post-spawn tail, and the fate-side classify-and-rewrite writer) into an `adapter_launch/` package and a root `sidecar_failure.py`, in 15 serial pull requests (PRs) plus a later 16th round that needs an architecture decision record (ADR). Fourteen decisions follow: the doc's 11 open questions (Q), 2 added decisions (A), and 1 choice that a drafted issue waits on (D). A third drafted issue, a double `launch_failed` when an error-path Sidecar write fails, waits on no design choice beyond the line budget in ADP-A2.

### ADP-Q1. Keep call-time reach-back to Adapter globals during extraction
**Decide:** During steps 3 to 10, should the extracted phases reach the worktree functions through each Adapter module's globals at call time (no test edits until retarget steps 12 and 14), or should the test patch sites be retargeted inside the extraction PRs?

**Today:** Tests patch `create_worktree`, `create_review_checkout`, `remove_worktree` and `remove_review_checkout` as attributes of `claude_code` and `devin_shell` on about 62 lines in 25 test files, including the per-module loop at `tests/test_launch_failed_events.py:59-74`. The repo already reaches back at call time for this reason at `src/charlie_work/tee_launch.py:92-97`.

**Options:** (a) reach-back: extraction PRs edit no test, and steps 12 and 14 delete the old names so a missed patch site raises `AttributeError`; (b) retarget inside each extraction PR: no scaffolding, but each PR also edits about 25 test files and step 3 must rewrite the very test that proves it preserved behaviour.

**Recommendation:** (a) Accept reach-back; file steps 12 and 14 as issues before step 3 merges, and land the source-scan guard `test_adapter_launch_guards.py` in step 3 so a phase that imports the worktree functions itself fails at once. Confidence: high.

**Why:** Unchanged direct-call tests are the strongest evidence that an extraction changed no behaviour, and mixing patch moves into a rewrite PR hides behaviour changes among test moves. Deleting the old names in steps 12 and 14 makes divergence impossible to miss. Cost: two extra PRs and a required ops parameter built from module globals for several weeks.

**Best case against:** The scaffolding is transitional code that exists only for tests, carried for weeks in two invariant-heavy modules.

**Gates:** Step 3 and the shape of steps 7, 8, 12 and 14; step 1 can start now.

**If wrong:** Extra indirection but no wrong behaviour, reversible by doing steps 12 and 14.

### ADP-Q2. Keep record_failure as the fate-side writer interface
**Decide:** Should `AdapterFateProfile.record_failure` stay the caller-facing way to run the fate-side classify-and-rewrite writer, or be removed later in favour of a direct view-kind call guarded on `profile.sidecar`?

**Today:** `record_failure` is a field at `src/charlie_work/adapter_fate_profile.py:48`, filled by four late-bound shims (`:96-127`) and `None` for the command and manual profiles, which also have no Sidecar. Ten guard sites in `dead_sessions.py`, `apply_stalled.py`, `reconcile.py`, `dead_worker_classification.py` and `dead_sidecar_guard.py`, plus the `can_record_failure` flag (`decide_stalled.py:162`), key on it.

**Options:** (a) keep it, backed by one late-bound factory: no caller edits; (b) remove it later: edits 10 sites in five fate-side modules outside this design and revises the issue #3092 seam, probably with an ADR.

**Recommendation:** (a) Keep `record_failure`, do not schedule its removal, and add a test asserting `(p.record_failure is None) == (p.sidecar is None)` for every profile. Confidence: high.

**Why:** The field is the capability flag the dead-Worker sweep already reasons with, and removing it fixes no defect. The only real cost is a duplicated fact that could drift, which the equivalence test closes.

**Best case against:** A single guard on `profile.sidecar` would remove one field and four shims.

**Gates:** Nothing in steps 1 to 15.

**If wrong:** Low; removal can land later as its own PR and ADR.

### ADP-Q3. Apply the collect-gate exemption twice, steps kept separate
**Decide:** Steps 11 and 15 remove collected test ids and each needs the `collect-gate-exempt` Escape hatch; apply it twice, or merge the two steps, and how does step 14 avoid a third application?

**Today:** The collect-only gate fails a PR that deletes or renames collected leaves until the operator applies the label and reruns (`docs/RUNBOOK.md:250-290`). Step 11 renames 8 leaves (`tests/test_worker_fate_seams.py:485-515`); step 14 deletes `devin_terminal_record.py`, removing one per-path leaf in `test_host_ports_guard.py` (which has `_RETIRED_LIVENESS_MODULES` at `:57`) and one in `test_sink_statuses_no_literal_pair.py` (no retired list, parametrized at `:63-70`, although `test_host_ports_guard.py:26-28,55-56` claims it has `_RETIRED_MODULES`).

**Options:** (a) apply twice, keep 11 and 15 separate, and add a retired list so step 14 needs none; (b) merge 11 and 15: one exemption, but one PR that deletes public names and retires tests depending on the step 1, 5 and 9 matrices; (c) apply three times, including step 14.

**Recommendation:** (a) Apply the exemption for steps 11 and 15 separately; add the empty `_RETIRED_MODULES` mechanism to `test_sink_statuses_no_literal_pair.py` as a standalone fix ahead of the round, and in step 14 append `devin_terminal_record.py` to both that tuple and `_RETIRED_LIVENESS_MODULES`. Confidence: high.

**Why:** One label and a rerun is cheap, while a merged PR breaks one-Worker-one-PR and mixes a name deletion with retirements that depend on later matrices. The retired list also fixes a stale docstring claim and saves an exemption on every future module deletion. Cost: about 5 lines of test code and two operator interventions.

**Best case against:** The first recommendation was amended: step 14 removes two leaves, not one, so naming only the new list would still have needed an exemption.

**Gates:** PR plans for steps 11, 14 and 15; steps 1 to 10 proceed.

**If wrong:** Low; steps 11 and 15 can still be merged later.

**Only you know:** Whether you can apply the label and rerun within a Worker PR's normal turnaround; a held PR blocks the serial chain.

### ADP-Q4. Approve the four named behaviour changes individually
**Decide:** Approve or reject each: (a) one shared missing-`head_sha` error text (step 2); (b) Devin stops seeding the recovery counter on a Reviewer launch (step 4); (c) Devin reads its process start time outside the `Popen` try (step 6); (d) `writes_terminal_record` gates the watcher for every harness (step 13).

**Today:** (a) Texts differ at `src/charlie_work/claude_code.py:1196` and `src/charlie_work/devin_shell.py:340` and nothing reads either. (b) `devin_shell.py:307` seeds on review while the review checkout takes no recovery (`review_checkouts.py:76-84`). (c) The start-time read sits inside the try whose `except OSError` tears down the worktree (`devin_shell.py:566-574`), though the real probe returns `None` instead of raising (`process_utils.py:246-313`). (d) Only `devin_terminal_record.py:58-66` reads the flag; `claude_code.py:1540-1544` starts the watcher unconditionally, and all four Popen-backed profiles declare True.

**Options:** (a) approve all four as separate PRs; (b) reject the shared text and pass a per-Adapter label; (c) reject the start-time move, keeping a path that tears down a live Worker's worktree; (d) reject the gate, leaving the flag a declaration only Devin honours.

**Recommendation:** (a) Approve all four as separate PRs; for (d) keep fail-open on a lookup error and land it after step 7 so its lines fit, and fix the `adapter_fate_profile.py:54-59` comment that omits opencode. Confidence: high.

**Why:** Each change removes dead behaviour or makes a declared contract true, and none changes a field name or on-disk shape. (b) also removes a crash path: Devin reads the Worker Sidecar on a Reviewer launch, which can raise `UnicodeDecodeError` (ADP-A1). (c) closes a fail-open path; note Devin's try catches only `OSError` (`devin_shell.py:572`), so any other error from the probe already escapes. Cost: (d) adds an import and a lookup to `claude_code.py` that is a no-op today.

**Best case against:** (c) and (d) guard against conditions production never reaches today and could be documentation fixes rather than code.

**Gates:** (a) step 3; (b) step 4; (c) step 7; (d) step 14's `spawn_ops_for` default.

**If wrong:** Each is one small PR, individually revertible.

**Only you know:** Whether any external log search or alert matches `launch_claude_worker(review=True) requires head_sha` or the Devin equivalent.

### ADP-Q5. Keep the launch INFO logger and fix its adapter label
**Decide:** Must the issue #646 `worker launch:` INFO line stay on the `charlie_work.claude_code` and `charlie_work.devin_shell` loggers, and should api and opencode launches log their own Adapter name instead of `adapter=claude-code`, now or at step 16?

**Today:** `src/charlie_work/claude_code.py:1559` hard-codes `adapter=claude-code`, although `api_worker.py:299,359` and `opencode_worker.py:461,502` pass `adapter_kind` `api` and `opencode`, which the same function already uses for the Sidecar and Terminal record suffixes; `devin_shell.py:606-618` logs `adapter=devin-shell`. No reader of the text or the logger names exists in src, tests, scripts or docs.

**Options:** (a) keep the loggers and log `adapter_kind` now in a standalone PR before step 5; (b) keep the loggers and defer the label to step 16, so step 5 pins the mislabel; (c) log `adapter_kind` for opencode but keep `claude-code` for api as the name of the CLI it runs; (d) move the line to the `adapter_launch.spawned` logger.

**Recommendation:** (a) Keep each launch function's logger via `announce`, and fix the label now with `adapter=%s` and `adapter_kind`, budgeted as +1 line in `claude_code.py`; also correct the adjacent comment that places `_log_worker_census` in `workflow.py` (it is at `dead_worker_sweep/effects_sessions.py:408`). Confidence: high.

**Why:** The line exists to answer which Adapters were running at a given time, and under (b) or (c) an api launch cannot be told apart from a claude-code launch. Landing before step 5 means the post-spawn matrix pins the fixed text. Cost: operator-visible text changes for api and opencode, and one of the two lines of headroom (ADP-A2); the drafted issue lists the comment fix out of scope, so it needs a one-line addition or a follow-up.

**Best case against:** The first recommendation was amended: the fix is not line-neutral, because ruff format puts the new argument on its own line.

**Gates:** Step 7's `announce` shape; the label fix should precede step 5.

**If wrong:** An external count keyed on `adapter=claude-code` shifts to the new labels; a one-line revert.

**Only you know:** Whether any log query, dashboard or personal script outside the repo greps `worker launch: adapter=claude-code` or filters on those logger names.

**Unblocks:** `launch-info-line-misnames-adapter` (filed as issue 3353).

### ADP-Q6. Fix the post-spawn no-Sidecar gap after phase 2
**Decide:** File the "live process with no Sidecar" defect as its own issue, and land its fix before phase 2 (in all three copies) or after step 8 (once, in `complete_launch`)?

**Today:** After `Popen`, `claude_code.py:1522-1593` starts the watcher (thread start can raise `RuntimeError`, `terminal_status.py:259-260`) and ends with an unguarded `return _write_record(...)`; `devin_shell.py:585-640` and `devin_review_resume.py:288-307` have the same shape. A raise there escapes the launch function while the process runs; for Worker launches `adapters.py` turns it into `ok=False` with no pid via `_launch_exc_result` (for example `adapters.py:412,472`), and for the Reviewer port `host/launch.py:240-242` does. A failing test reproduces it for both Adapters.

**Options:** (a) file now, fix once in `complete_launch` after step 8; (b) file now, fix in all three copies before phase 2 (the drafted issue's shape); (c) do not file.

**Recommendation:** (a) File it now and land the fix after step 8, rewriting the drafted issue's Change against `complete_launch`; the shape of the fix is ADP-D1. Confidence: medium.

**Why:** Before step 3, `claude_code.py` sits at 1798 of 1800 lines, so three guarded copies force comment condensation now and a second rewrite when step 7 extracts the tail; after step 8 it is one function with a fake-process test. Cost: the rare hazard stays open through steps 1 to 8, as it has until now.

**Best case against:** The orphaned Worker can still push and open PRs while no reaper sees it, which argues for fixing it before eight more PRs land. The first recommendation was also amended: its fix shape (write the Sidecar, return failure) leaves a failed launch beside a live-looking Sidecar, and the redispatch hazard runs through the recovery dict's `worker_pid` (`worktree.py:2975-3095`), not the writer marker.

**Gates:** No step in 1 to 15; the issue depends on step 8.

**If wrong:** One Issue gets a duplicate launch or an orphaned Worker, recoverable by hand.

**Only you know:** Whether you have ever seen a Worker or Reviewer running with no Sidecar on the host; that would argue for (b).

**Unblocks:** `post-spawn-sidecar-failure-strands-live-worker` (filed as issue 3354).

### ADP-Q7. Add three launch artefacts to the CONTEXT.md glossary
**Decide:** Which of Terminal record, Writer marker, Review checkout and Launch phase should become canonical terms in CONTEXT.md?

**Today:** CONTEXT.md defines Terminal state (`:41`) and Sidecar (`:84`) but none of the four. Code calls the Terminal record "terminal status" in 23 files against "terminal record" in 15, calls the Writer marker `write_worktree_marker`/`read_worktree_marker` ("worktree marker" in 9 files, as many as "writer marker"), and uses "launch phase" once; "Terminal state" already means lifecycle labels.

**Options:** (a) add all four; (b) add the three on-disk artefacts and leave out Launch phase; (c) add none this round.

**Recommendation:** (b) Add Terminal record, Writer marker and Review checkout as a docs-only PR before step 3; each entry lists the code alias to avoid ("terminal status file", "worktree marker"), and Terminal record says it is unrelated to Terminal state. Confidence: medium.

**Why:** These are durable artefacts the operator and fate code both meet, and Terminal record collides with Terminal state, which is what a glossary resolves. Launch phase names a code structure from one design. Cost: one docs PR.

**Best case against:** The first recommendation was amended: without the aliases, the glossary steers readers to the wrong grep.

**Gates:** Soft gate before step 3 so new docstrings use the terms.

**If wrong:** Trivial; glossary entries can be edited.

### ADP-Q8. Place the launch phases in an adapter_launch package
**Decide:** Accept a new `src/charlie_work/adapter_launch/` package (`checkout.py`, `spawned.py`) plus a root `sidecar_failure.py`, or put the phases in two root modules beside `tee_launch.py`?

**Today:** The package root already has subpackages in the frozen-ports style (`merge_path/`, `dead_worker_sweep/`, `host/`), while `tee_launch.py` sits at the root. `tests/test_dormant_fleet_marking.py:265-267` ignores a bare `from charlie_work import X`, so an importer in that form would be invisible to the island check.

**Options:** (a) package plus root `sidecar_failure.py`: one directory for the source-scan guard, plus an `__init__.py` re-export surface; (b) two root modules: no re-export surface and shorter retarget paths.

**Recommendation:** (a) Accept the package; every importer uses a relative or dotted import and lands in the same PR as the package. Confidence: medium.

**Why:** The two phases share value types and one guard directory, and `sidecar_failure.py` runs at reap time, so it belongs outside the package. Cost: an `__init__.py` to keep in sync. Stakes are low either way.

**Best case against:** The only existing launch phase, `tee_launch.py`, is a root module, and two root modules need no re-export surface.

**Gates:** Step 3 (file paths).

**If wrong:** Moving modules later means another patch-site retarget; moderate churn, no behaviour risk.

### ADP-Q9. Keep the fate-side writer as one function
**Decide:** For phase 3, build the fate-side classify-and-rewrite writer as a pure decide table (gather facts, decide, apply), or keep one function tested with `tmp_path`?

**Today:** Both writers run one linear sequence with early returns (`claude_code.py:1658`, `devin_failure_classification.py:132`) ending in one atomic Sidecar write and one Quota ledger call. The only branch with fleet-wide effect is the Devin harness-auth gate, whose decision is already the separate predicate `_harness_auth_allowed` (`devin_failure_classification.py:237`).

**Options:** (a) one function, `record_sidecar_failure`, tested per view kind with `tmp_path` and the step 9 matrix; (b) gather, decide, apply with frozen fact and decision types: better isolation, several more types for a short flow.

**Recommendation:** (a) Keep one function backed by the step 9 matrix, and unit-test `_harness_auth_allowed` directly. Confidence: medium.

**Why:** Every input is a file under `tmp_path`, so the tests are fast and exercise the real writers. The fleet-wide risk is covered by matrix rows pinning ledger source and gate per kind. Cost: less unit-level isolation for the harness-auth branch.

**Best case against:** The harness-auth branch restricts a harness fleet-wide (`devin_failure_classification.py:258-263`) and deserves isolated tests.

**Gates:** Shape of step 10.

**If wrong:** A later refactor into a decide table is local to one module.

### ADP-Q10. Run this round before the typed Reviewer request
**Decide:** Should steps 1 to 15 land before or after the typed Reviewer launch request on the Reviewer launch Host port, and before or after a worktree change that returns failure kinds as values?

**Today:** The typed Reviewer request is not designed: `docs/design/2026-12-11-deepening-reviewer-claim.md:59` lists it as a neighbour and `:326` sequences it after that design's steps 10 and 6. No design proposes worktree failures as values; the git-probes design keeps raising `WorktreeProbeFailedError` and leaves Adapters unchanged (`docs/design/2026-12-11-deepening-git-probes.md:299`), but its step 15 (`:288`) adds a raise in rework attach that this design's step 1 checkout matrix would pin.

**Options:** (a) run steps 1 to 15 first and wait for neither; (b) wait for the typed Reviewer request so `CheckoutPlan` is designed with it; (c) wait for a worktree failures-as-values change.

**Recommendation:** (a) Run steps 1 to 15 first and keep step 16 after the typed request; run git-probes steps 13, 15 and 18 wholly before or wholly after this design's step 1, and keep phase-1 steps out of the week that reviewer-claim edits Reviewer fixtures. Confidence: medium.

**Why:** Steps 1 to 15 change no launch signature, so they cannot conflict in shape with the typed request, and waiting for an undesigned change stalls the round indefinitely. Cost: rebase work if reviewer-claim lands in parallel on the same fixtures.

**Best case against:** Interleaving with git-probes would pin one worktree behaviour in the step 1 matrix and then edit it; the order across the 2026-12-11 deepening designs is a scheduling choice the code cannot settle.

**Gates:** When step 1 starts relative to the reviewer-claim and git-probes rounds; all of step 16.

**If wrong:** If a failures-as-values change is designed later, `checkout_failure_from` becomes a thin table; small rework.

**Only you know:** Your intended order across the 2026-12-11 deepening designs, and whether a worktree failures-as-values change is planned outside the design docs.

### ADP-Q11. Draft the step 16 ADR when that round opens
**Decide:** Draft the ADR for step 16 (one `launch_failed` constructor, a per-harness launch policy, a launch request) now, or when that round opens?

**Today:** Step 16 is a separate round sequenced after the typed Reviewer request, which does not exist yet. ADR-0009 (`docs/adr/0009-reviewer-launch-exceptions-are-per-pr-failures.md`) makes `host/launch.py`'s `error_record` the Reviewer port's failure constructor, and step 16 must sit below that port; steps 1 to 15 contradict no ADR.

**Options:** (a) draft now: surfaces any ADR-0009 conflict early but decides against a request shape that does not exist; (b) draft when the round opens.

**Recommendation:** (b) Draft it when the step 16 round opens, and record the deferral in one line in the design doc's status section now. Confidence: high.

**Why:** The ADR would settle emit order and Devin's `session_id` drift, which depend on the typed request's shape, so an early draft would likely be rewritten. Cost: the decision stays implicit for a few weeks.

**Best case against:** Drafting early could expose a conflict with ADR-0009 sooner.

**Gates:** Nothing in steps 1 to 15.

**If wrong:** Negligible.

### ADP-A1. File the small launch defects ahead of extraction
**Decide:** The design says no defect needs a fix, but five turned up; which become standalone issues, and when does each land relative to the steps?

**Today:** (1) The INFO line mislabels api and opencode launches (ADP-Q5). (2) Both `_read_sidecar_inconclusive_count` copies (`claude_code.py:320-337`, `devin_shell.py:180-196`) catch only `(OSError, json.JSONDecodeError)`, so a Sidecar starting with byte 0xff raises `UnicodeDecodeError` out of a recovery launch, because the call precedes the checkout try (`claude_code.py:1100-1105`, `devin_shell.py:307-312`); reproduced for both. (3) `test_host_ports_guard.py` names a `_RETIRED_MODULES` that does not exist (ADP-Q3); (4) the live process with no Sidecar (ADP-Q6); (5) the Devin start-time teardown (ADP-Q4 c).

**Options:** (a) file (1) to (3) now ahead of the steps that would pin them, (4) after step 8, and leave (5) as step 6; (b) fold all five into the extraction steps as named behaviour changes; (c) file nothing until the round is accepted.

**Recommendation:** (a) Land (1) before step 5; land (2) before step 4 by widening both catches to `(OSError, ValueError)`, with a step 4 matrix row that keeps that catch in the single reader; land (3) as the empty `_RETIRED_MODULES` mechanism; sequence (4) after step 8; keep (5) as step 6. All pre-step-3 edits to `claude_code.py` together add at most 2 lines. Confidence: high.

**Why:** Each fix is a line or two, independent of the extraction, and landing it first means the matrices pin corrected behaviour instead of bugs. Folding them in would break the design's rule that extraction PRs change no behaviour. (2) is unlikely because Sidecars are written atomically, but when it fires it breaks the errors-as-values invariant. Cost: three small PRs ahead of the round sharing 2 lines of headroom; (2) and (3) have no drafted issue yet.

**Best case against:** The first recommendation was amended: it had the order reversed (the INFO line is pinned by step 5, the counter readers are replaced in step 4) and called fix (1) line-neutral. Fix (2) patches two functions that step 4 deletes, so it could land only there.

**Gates:** Steps 4 and 5 for (2) and (1); step 14 for (3); step 8 for (4).

**If wrong:** Small; each fix is independently revertible.

**Unblocks:** issue drafts `launch-info-line-misnames-adapter` (filed as issue 3353), `post-spawn-sidecar-failure-strands-live-worker` (filed as issue 3354).

### ADP-A2. Share the claude_code.py line headroom and reorder step 13
**Decide:** `claude_code.py` is 1798 lines against an 1800-line file-size mark; how do the PRs that add lines there share the headroom, and where does step 13 go given that the mark lowers automatically?

**Today:** `tests/test_file_size_ratchet.py:500-534` runs `refresh_file_size_ratchet.py --check` and fails any PR that leaves a lowerable mark unlowered, and marks are `ceil(lines/200)*200`, so the PR that takes the file to 1600 lines or fewer must lower the mark to 1600 in the same diff. Steps 3, 7 and 10 shrink the file by about 55, 30 and 110 lines (to about 1603), while step 13 and the defect fixes add lines.

**Options:** (a) keep 1800, treat the 2 lines as one budget for every PR before step 3, and order step 13 before step 10 or require it line-neutral; (b) allow additions and raise the mark; (c) keep the design's order, with step 13 after the mark may have dropped.

**Recommendation:** (a) Keep the 1800 mark, share the 2-line budget, order step 13 before step 10, and correct section 9 step 10 from "may lower the mark" to "must lower it if the file reaches 1600 or fewer lines". Confidence: high.

**Why:** Raising the mark undoes the pressure that motivated the extraction. The double-`launch_failed` fix (+1) and the INFO-line fix (+1) already spend the whole budget, so step 2 must be strictly line-neutral and a pre-phase-2 post-spawn fix must net zero by condensing comments. Cost: Workers write early fixes carefully, and one step moves.

**Best case against:** The first recommendation was amended: it treated lowering the mark as optional ("do not lower until step 13"), but the fixed-point test makes lowering automatic in whichever PR crosses 1600.

**Gates:** PR specs for step 2, the ADP-A1 fixes and the three drafted issues; the order of steps 10 and 13.

**If wrong:** A Worker PR fails the ratchet check and needs a rework round; no behaviour risk.

**Unblocks:** issue drafts `sidecar-write-failure-double-launch-failed` (filed as issue 3339), `launch-info-line-misnames-adapter` (filed as issue 3353), `post-spawn-sidecar-failure-strands-live-worker` (filed as issue 3354).

### ADP-D1. Abort or keep a Worker whose post-spawn step fails
**Decide:** When the Sidecar write or the watcher start fails after a successful spawn, should the launch stop the spawned Worker and return an error record, or keep it and return the success record without a Sidecar?

**Today:** A raise from the watcher start or the Sidecar write (`claude_code.py:1593`, `devin_shell.py:640`) leaves the process running while dispatch reports `ok=False` with no pid. `worker.iter_workers` (`src/charlie_work/worker.py:949`) builds the live Worker set from Sidecars only, so no reaper, stall check or health classification sees that Worker, though it can still push and open PRs.

**Options:** (a) abort on any post-spawn failure: kill the process tree without waiting, remove the Writer marker, tear down the checkout, emit one `launch_failed` (`internal`); (b) keep the Worker: log and return the success record, leaving it invisible until something rewrites the Sidecar (nothing does today); (c) split: a watcher-start failure is logged and the launch continues with its Sidecar, a Sidecar-write failure aborts as in (a); (d) return an error record carrying pid and start time without stopping the process.

**Recommendation:** (c) Abort only on a Sidecar-write failure; treat a watcher-start failure as best-effort, as the Writer marker write already is. Confidence: medium.

**Why:** A Worker that runs and is recorded nowhere is worse than a lost launch, which the normal failed-launch path redispatches; (d) is today's contradiction with a pid attached. A watcher failure loses only the Terminal record (exit evidence) while the Sidecar still records the pid, so killing for it discards a working launch. Cost: the drafted issue's Change, written for (a), must narrow its watcher handling to log-and-continue, and an abort wastes Worker start-up time on a rare path.

**Best case against:** Aborting kills a Worker that may already have started work and the abort path must never wait on the process (Adapters must not block); keeping it loses only tracking, not work.

**Gates:** The post-spawn issue only; no design step.

**If wrong:** Rare either way; the choice lives in one guarded block and is revertible, but an invisible Worker needs manual cleanup while a lost launch recovers on its own.

**Unblocks:** `post-spawn-sidecar-failure-strands-live-worker` (filed as issue 3354).
