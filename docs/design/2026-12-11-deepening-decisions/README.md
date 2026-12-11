# Deepening survey: open decisions

The eight designs in this directory's parent (see [`../2026-12-11-deepening-survey.md`](../2026-12-11-deepening-survey.md)) leave 126 decisions open. This register lists every one with its context, options, a recommendation and the reasoning. Nothing here is decided: each entry is waiting on the Operator.

How each recommendation was produced: one reviewer read the design and the code and wrote a recommendation with evidence; a second reviewer then tried to knock it down. Where the second reviewer disagreed, the recommendation shown is the amended one and the entry's "Best case against" line carries the objection. Of the 126, the second reviewer agreed on 67, amended 51, reversed 1, said 1 was the Operator's alone to call, and 6 were added after the review.

Entry IDs are a design prefix plus `Q` (an open question from the design doc), `A` (a decision the review added) or `D` (a choice that exists only because a defect fix needs it).

## How to answer

Reply by ID. "Approve all recommendations except GIT-Q2 and RLD-Q8" is enough. Section 2 is the short list that releases defect fixes; the rest shape the refactors and can wait.

## 1. Defect issues already filed

These fixes are the same under every option in this register, so they were filed with the Ready label and need nothing further.

| Issue | Title |
|---|---|
| [3335](https://github.com/Senkichi/charlie-work/issues/3335) | A stale Aviator-blocked approved PR defers every Reconcile because the requeue-cap check re-takes the held state lock |
| [3336](https://github.com/Senkichi/charlie-work/issues/3336) | One charlie mop-up --fix with drift advances a dead Worker's inconclusive-probe deferral counter twice |
| [3337](https://github.com/Senkichi/charlie-work/issues/3337) | A suite result written as the runner exits, between the gate's result read and liveness probe, is deleted and the suite reruns as an orphan |
| [3338](https://github.com/Senkichi/charlie-work/issues/3338) | fleet review-queue and fleet operator-queue crash with TypeError when a registry entry has no repo_root |
| [3339](https://github.com/Senkichi/charlie-work/issues/3339) | A Sidecar write failure on a launch error path emits launch_failed twice for one failed launch |
| [3340](https://github.com/Senkichi/charlie-work/issues/3340) | Fresh dispatch dry-run reports would-dispatch for issues the live pass skips as dispatch-blocked |
| [3341](https://github.com/Senkichi/charlie-work/issues/3341) | GitHub.run with allow_failure=True raises GitHubError for --json reads when the repository slug cannot be resolved |

Two notes. Issue 3336 carries a `Blocked by` marker on 3335 because both edit `_reconcile_locked`. Issue 3335 turns on a repair that has never run in production (the capped re-add of the merge-queue label on a stale Aviator-blocked approved PR); watch `reconcile` events with payload kind `aviator_stale_blocked` after it lands, and set `auto_merge.mergequeue_requeue_cap` to 0 if it misbehaves.

## 2. Defect fixes waiting on a choice

23 more defects are confirmed with a failing test, but the fix depends on a choice that is yours. Their drafted issues are in [`held-issues/`](held-issues/), unfiled. Once a choice is made the draft is amended as noted, filed with the Ready label, and its file here is deleted.

Several designs also ask whether a defect fix should land now, on its own, ahead of the refactor it was found in (FRL-A1, GIT-A2, REC-A3, REC-Q6, LMG-A1, RC-A3, ADP-A1, GH-A2, GH-A3, RLD-Q9). The instruction to file defect issues answers those with yes, so they are not repeated below.

**1. [GIT-Q1](git-probes.md#git-q1-reset-guard-what-a-failed-commit-count-does)**: Reset guard, branch not on origin, commit count fails: raise a probe failure, return the local-commits refusal, or keep permitting the reset.

- Recommendation: Raise `WorktreeProbeFailedError`.
- Why: A failed count is not evidence either way, and every caller already catches this error and fails closed. Today a transient lock can delete the only copy of a Worker's commits.
- Releases: [`reset-guard-count-fail-open`](held-issues/reset-guard-count-fail-open.md)
- On your yes: File as drafted, plus a list of the five callers and their outcome.

**2. [GIT-Q2](git-probes.md#git-q2-reset-guard-remote-tip-missing-from-the-local-store)**: Reset guard, origin tip not in the local object store: keep the judgment Escalation, or treat it as a probe failure and redispatch.

- Recommendation: Keep the Escalation for a missing remote object; raise a probe failure only when both commits are present and ancestry still cannot be answered. Reword the refusal to say what is known.
- Why: A missing object is deterministic, so redispatch would loop to the cap. A fetch inside a safety guard adds a network failure mode.
- Releases: [`reset-guard-ancestry-error-as-diverged`](held-issues/reset-guard-ancestry-error-as-diverged.md)
- On your yes: File with one amendment: allow the refusal rewording (the draft forbids it), keeping the substring `local commit`.

**3. [GIT-Q3](git-probes.md#git-q3-rework-attach-refuse-on-a-failed-ancestry-probe)**: Rework attach, ancestry probe fails with the local branch present: refuse, or keep moving the branch to origin. Also whether the origin-only attach gets a truthful `reclaimed` value.

- Recommendation: Refuse with `WorktreeProbeFailedError`; resolve the local ref first so the ordinary origin-only attach keeps working; give that attach its own value (for example `fetch-origin:local-absent`).
- Why: A transient git error should not move a branch that is ahead of origin.
- Releases: [`rework-attach-ancestry-error-moves-branch`](held-issues/rework-attach-ancestry-error-moves-branch.md)
- On your yes: File with the new `reclaimed` value pulled into scope (the draft leaves it out).

**4. [GIT-Q4](git-probes.md#git-q4-recovery-read-an-undetermined-count-as-has-commits)**: `create_worktree` recovery, commit count fails or is not an integer: read it as has-commits (attach) or as no-commits (prune).

- Recommendation: Read it as has-commits at both recovery sites.
- Why: Reusing a stale branch now and then costs far less than pruning a dead Worker's commits, and the reset guard is a weak backstop because the same git command fails in both places.
- Releases: [`recovery-failed-count-prunes`](held-issues/recovery-failed-count-prunes.md)
- On your yes: File as drafted.

**5. [GIT-Q5](git-probes.md#git-q5-salvage-push-name-for-a-failed-ancestry-probe)**: Salvage push, ancestry probe fails: a new transient skip reason, or reuse `remote_probe_failed`.

- Recommendation: New transient reason, named like its neighbours (`ancestry_failed`).
- Why: Keeps events.db honest about a local failure; two local-failure reasons are already transient.
- Releases: [`salvage-push-ancestry-error-as-diverged`](held-issues/salvage-push-ancestry-error-as-diverged.md)
- On your yes: File with the reason renamed (the draft says `ancestry_probe_failed`) and the `salvage_retry` docstring updated.

**6. [FRL-Q1](fleet-registry-lane.md#frl-q1-rootless-registry-entry-becomes-a-stale-entry)**: A `fleet.json` entry with no `repo_root`: stale and prunable after `grace_days`, stale but never pruned, or left meaning the cwd.

- Recommendation: Stale and prunable.
- Why: Today such an entry runs a real Lane on the charlie-work checkout under another repo's key. The entry holds no root to lose, and undated entries are never pruned.
- Releases: [`rootless-entry-runs-lane-on-cwd`](held-issues/rootless-entry-runs-lane-on-cwd.md)
- On your yes: File as drafted, plus the heartbeat script's raw reader; the retirement sweep keeps reporting rootless as blocked.

**7. [FRL-Q2](fleet-registry-lane.md#frl-q2-blank-state_dir-in-the-live-count-walker)**: Blank or null `state_dir` in the live-count walker: skip and report the repo, or derive the state dir from `repo_root` and the repo's config.

- Recommendation: Derive it; skip and report only if the derived directory is missing.
- Why: Skipping a repo in a cap count fails open: its live Workers stop reserving budget and main-sync stops syncing it.
- Releases: [`live-count-blank-state-dir-is-cwd`](held-issues/live-count-blank-state-dir-is-cwd.md)
- On your yes: Rewrite the Change (the draft implements skip-and-report), then file.

**8. [FRL-Q3](fleet-registry-lane.md#frl-q3-one-meaning-for-a-relative-config_path)**: Relative `config_path` in `fleet.json`: anchor at the entry's `repo_root` where registry entries are read, anchor inside the config loader, reject it, or leave two meanings.

- Recommendation: Anchor at `repo_root` on the registry read sites; the CLI `--config` keeps its cwd meaning.
- Why: Today a Lane can run on defaults while retirement reads the real file. Anchoring in the loader would break a relative `charlie --config`.
- Releases: [`relative-config-path-two-meanings`](held-issues/relative-config-path-two-meanings.md)
- On your yes: File as drafted, naming the heartbeat script and foreman reader as known cwd-relative readers.

**9. [FRL-Q5](fleet-registry-lane.md#frl-q5-non-mapping-repos-field-is-an-empty-registry)**: `fleet.json` parses but `repos` is not an object: readers see zero repos and writers start fresh with a warning, or writers refuse to overwrite until a hand fix.

- Recommendation: Zero repos for readers, writers start fresh with a warning that names the discarded shape.
- Why: Matches the existing corrupt-JSON branch and stops the crash in every Fleet pass. Cost: the first registering command rewrites the damaged file.
- Releases: [`non-mapping-repos-crashes-readers`](held-issues/non-mapping-repos-crashes-readers.md)
- On your yes: File as drafted, with the warning and the heartbeat reader's error shape added.

**10. [RLD-Q2](rework-launch-decision.md#rld-q2-stop-the-sweep-restore-double-stamping-redispatch_at)**: A Rework launch and the sweep's restore of that same dead Worker both stamp `redispatch_at`: keep the double count, or count each launch-and-death cycle once.

- Recommendation: Count once: the restore stops appending. Land as its own behaviour-change issue.
- Why: Later contracts treat the launch stamp as the one attempt record, and the restore (added on purpose by issue 315) is the outlier. Cost: up to one more paid Worker session per death loop.
- Releases: [`rework-restore-double-stamps-redispatch`](held-issues/rework-restore-double-stamps-redispatch.md)
- On your yes: File as drafted.

**11. [RLD-Q4](rework-launch-decision.md#rld-q4-windowed-death-tally-in-the-sweep-restore)**: Sweep restore death tally: compare windowed deaths as dispatch does, and stop the throttle arm writing its windowed list back. One issue or two.

- Recommendation: One issue: compare windowed, keep persisting the raw list, write `worker_death_at` only when a death was credited.
- Why: Fixing one half alone leaves either a wrong tally or a truncating write. Cost: caps trip later on issues with a no-op checkpoint.
- Releases: [`restore-counts-raw-deaths-outside-window`](held-issues/restore-counts-raw-deaths-outside-window.md), [`throttle-restore-truncates-death-history`](held-issues/throttle-restore-truncates-death-history.md)
- On your yes: Fold the two drafts into one issue, then file.

**12. [RLD-Q8](rework-launch-decision.md#rld-q8-meaning-of-max_auto_redispatch-set-to-zero)**: `watchdog.max_auto_redispatch: 0`: document that 0 disables automatic Rework, guard the pre-check, give cap 0 one honest Escalation reason, or reject 0 at config load.

- Recommendation: Document it in RUNBOOK and do not file the draft. If a live config does set 0, file the honest-reason fix or the config-load rejection instead.
- Why: The drafted guard swaps one misleading reason for another and adds a paid launch on one route. Nothing in the repo sets 0.
- Releases: [`zero-cap-escalates-as-blocked-environment`](held-issues/zero-cap-escalates-as-blocked-environment.md)
- On your yes: Drop the draft, or replace it, depending on whether any live config sets 0.

**13. [LMG-Q1](local-merge-gate.md#lmg-q1-per-kind-relaunch-caps-or-one-combined-cap), [LMG-Q3](local-merge-gate.md#lmg-q3-unescalate-also-resets-resync-and-orphan-counters)**: After the counter fix, keep the three per-kind relaunch caps (3 orphan, 3 resync, 2 infra) or add one combined cap per gate episode. Also whether `charlie unescalate` resets the resync and orphan counters.

- Recommendation: Keep per-kind caps (worst case 8 relaunches, 9 suite runs); add both counters to the unescalate reset list.
- Why: Smallest change, and existing tests pin each cap's own Escalation reason. Today the episode is unbounded, so either option is a large gain.
- Releases: [`gate-relaunch-counters-reset-on-alternation`](held-issues/gate-relaunch-counters-reset-on-alternation.md)
- On your yes: File with three amendments from the review: carry the counters into the reuse settle, add the two reset fields, drop the removal of the counter defaults.

**14. [LMG-D1](local-merge-gate.md#lmg-d1-attach-failure-on-relaunch-escalate-or-carry-counters)**: A gate relaunch cannot attach its worktree: escalate (ends the episode), escalate on every launch, or retry silently with counters carried.

- Recommendation: Escalate only when the failure is on a relaunch; a first-launch failure stays a retry.
- Why: Closes this reset route in a few lines and makes the failure visible. Cost: one transient `git worktree` failure on a relaunch reaches the Operator queue.
- Releases: [`gate-counters-reset-after-attach-failure`](held-issues/gate-counters-reset-after-attach-failure.md)
- On your yes: File as drafted.

**15. [REC-Q5](reconcile-readonly.md#rec-q5-read-only-reconcile-stops-previewing-worker-repairs), [REC-D1](reconcile-readonly.md#rec-d1-dry-run-repo-pass-stops-reporting-launch-stalls)**: Read-only and dry-run Reconcile stop killing and stamping, so they also stop previewing what would happen to dead or launch-stalled Workers: accept the quieter report, or build a pure-read preview.

- Recommendation: Accept the quieter report and point the RUNBOOK mop-up section at `charlie roll-call`.
- Why: The preview only ever existed as a mutation. A real one needs the sweep's decide stage to run without side effects, which the design leaves alone.
- Releases: [`readonly-reconcile-mutates-host`](held-issues/readonly-reconcile-mutates-host.md)
- On your yes: File as drafted, with the RUNBOOK edit added.

**16. [ADP-Q5](adapter-launch-phases.md#adp-q5-keep-the-launch-info-logger-and-fix-its-adapter-label)**: The `worker launch:` INFO line logs `adapter=claude-code` for api and opencode launches: log the real Adapter now, defer to step 16, or keep `claude-code` for api as the name of the CLI.

- Recommendation: Log `adapter_kind` now, on the same loggers.
- Why: The line exists to answer which Adapters were running; today an api launch cannot be told apart from a claude-code launch.
- Releases: [`launch-info-line-misnames-adapter`](held-issues/launch-info-line-misnames-adapter.md)
- On your yes: File as drafted, plus the one stale comment next to it.

**17. [ADP-Q6](adapter-launch-phases.md#adp-q6-fix-the-post-spawn-no-sidecar-gap-after-phase-2), [ADP-D1](adapter-launch-phases.md#adp-d1-abort-or-keep-a-worker-whose-post-spawn-step-fails)**: A Sidecar write or watcher start fails after a successful spawn. Shape: stop the Worker on any failure, keep it, or stop it only when the Sidecar write fails. Timing: fix the three copies now, or once after the extraction reaches step 8.

- Recommendation: Shape: stop the Worker only on a Sidecar-write failure; a watcher failure is logged and the launch continues. Timing: fix now in the three copies unless you are approving the Adapter extraction, in which case file it blocked by step 8.
- Why: A Worker that runs and is recorded nowhere is worse than a lost launch. The review preferred waiting for step 8 because `claude_code.py` is 2 lines under its size mark; waiting only makes sense if the extraction is actually scheduled.
- Releases: [`post-spawn-sidecar-failure-strands-live-worker`](held-issues/post-spawn-sidecar-failure-strands-live-worker.md)
- On your yes: Rewrite the watcher handling to log-and-continue (the draft aborts on both), then file.

**18. [GH-Q2](gh-argv-edge.md#gh-q2-whether-refusing-ci_fleets-runner-token-mints-is-intended), [GH-A1](gh-argv-edge.md#gh-a1-read-only-client-for-allocation-minting-client-for-provisioning)**: ci_fleet's runner token mints raise `unsupported argv` through the charlie-work client: intended refusal, or a defect. If a defect, one client that can mint everywhere, or a read-only client for allocation and a minting client only for provisioning and scale-down.

- Recommendation: A defect; fix it with the split (read-only for allocation, minting only on provisioning sites).
- Why: README says `runner_scaling` mints tokens, and in scale-down the listener is already stopped when the mint raises, leaving a runner stopped but registered. The split makes the allocation-never-mints rule something the client enforces.
- Releases: [`ci-fleet-token-mint-refused`](held-issues/ci-fleet-token-mint-refused.md)
- On your yes: Rewrite the Change for the split (the draft adds rows to the shared argv table), then file.

**19. [GH-D1](gh-argv-edge.md#gh-d1-doctor-rows-after-a-failed-probe-target-lookup)**: `charlie doctor` cannot list a PR or issue to probe: the dependent rows fail, or stay passing warnings.

- Recommendation: Failing rows.
- Why: A probe doctor could not run should never show as passing. Cost: a transient rate limit can add up to three failing rows.
- Releases: [`doctor-probe-target-failure-read-as-none`](held-issues/doctor-probe-target-failure-read-as-none.md)
- On your yes: File as drafted.

**20. [RC-Q4 (step 14)](reviewer-claim.md#rc-q4-which-local-path-behaviour-changes-steps-11-to-17)**: Local path honours `max_consecutive_turn_limit_misses` before re-dispatching a Reviewer: yes or no.

- Recommendation: Yes.
- Why: The knob is honoured on the PR path and ignored on the Local path; on defaults it also fixes the Escalation reason that un-escalation resets by.
- Releases: [`local-turn-limit-miss-backstop-ignored`](held-issues/local-turn-limit-miss-backstop-ignored.md)
- On your yes: File as drafted.

**21. [RC-Q4 (step 15)](reviewer-claim.md#rc-q4-which-local-path-behaviour-changes-steps-11-to-17), [RC-D1](reviewer-claim.md#rc-d1-count-basis-for-the-local-process-cap)**: Local path honours `review_dispatch.max_local_review_processes`: yes or no, and counted against live Reviewer sessions or against the Local path's existing claim count.

- Recommendation: Yes, as a standalone fix; clamp the existing claim-based count.
- Why: The config comment promises a bound the Local path never applies. The claim-based clamp is the smaller edit and keeps one in-flight basis until the shared selection lands.
- Releases: [`local-max-local-review-processes-ignored`](held-issues/local-max-local-review-processes-ignored.md)
- On your yes: Rewrite the Change and its test for the claim-based clamp (the draft counts live sessions), then file.

**22. [RC-Q4 (step 17)](reviewer-claim.md#rc-q4-which-local-path-behaviour-changes-steps-11-to-17), [RC-D2](reviewer-claim.md#rc-d2-where-to-fix-the-zero-launch-review_dispatch-rollup)**: Local `review_dispatch` Events roll up as zero launches: add the three keys at the writer, fall back in the reader, or exclude Local Events from the rollup.

- Recommendation: Add `launched`, `failed` and `quota_hit` at the writer.
- Why: The only option that makes all three columns true, and it is additive, so existing readers ignore it.
- Releases: [`local-review-dispatch-event-zero-launches`](held-issues/local-review-dispatch-event-zero-launches.md)
- On your yes: File as drafted.

## 3. Every decision, by design

### Git probes (19)

Full entries: [`git-probes.md`](git-probes.md).

| ID | Decision | Recommendation | Confidence | Second reviewer | Needs a fact from you |
|---|---|---|---|---|---|
| [GIT-Q1](git-probes.md#git-q1-reset-guard-what-a-failed-commit-count-does) | When the reset guard's commit count fails for a branch not on origin, raise WorktreeProbeFailedError or return the local-commits refusal? | Raise WorktreeProbeFailedError and name all five callers and their fail-closed outcomes in the issue. | high | agreed |  |
| [GIT-Q2](git-probes.md#git-q2-reset-guard-remote-tip-missing-from-the-local-store) | Keep the reset guard's judgment Escalation when origin's tip is not in the local store, probe-failed only with both objects present? | Keep the Escalation for a missing remote object, raise probe-failed otherwise, and reword that refusal keeping 'local commit'. | medium | amended it | yes |
| [GIT-Q3](git-probes.md#git-q3-rework-attach-refuse-on-a-failed-ancestry-probe) | Should rework attach refuse on a failed ancestry probe, and should origin-only attach get its own reclaimed value? | Resolve the local ref first, raise probe-failed when inconclusive, and give origin-only attach its own reclaimed value. | high | agreed | yes |
| [GIT-Q4](git-probes.md#git-q4-recovery-read-an-undetermined-count-as-has-commits) | Should create_worktree recovery read a failed or non-integer commit count as 'has commits' instead of 'no commits'? | Read an undetermined count as 'has commits' at both recovery sites, taking the rework-style attach. | high | agreed |  |
| [GIT-Q5](git-probes.md#git-q5-salvage-push-name-for-a-failed-ancestry-probe) | Should a failed salvage push ancestry probe get a new transient skip reason or reuse remote_probe_failed? | Add a new TRANSIENT_SKIPS reason named after the local step, update the docstring, and narrow the claimed effect. | high | amended it | yes |
| [GIT-Q6](git-probes.md#git-q6-local-path-merge-on-an-inconclusive-fast-forward-check) | Should step 17 change the Local path merge's handling of an inconclusive fast-forward check, or be dropped? | Drop step 17 and keep the --no-ff route; if wanted anyway, use the existence-check hybrid. | medium | reversed it | yes |
| [GIT-Q7](git-probes.md#git-q7-push-argv-and-read-back-failure-classification) | Keep the push argv, and should every failed read-back after a successful push count as transient for salvage retry? | Keep the argv; persist a structured transient field in both emitters with a text-match fallback; rewrite the docstring rule. | high | amended it |  |
| [GIT-Q8](git-probes.md#git-q8-keep-per-client-git-timeouts) | Keep each client's git timeout permanently, or unify local probes at 60 seconds in a later step? | Keep each client's timeout bound in its GitExec and schedule no unification step. | high | agreed |  |
| [GIT-Q9](git-probes.md#git-q9-retry-reach-of-two-remaining-git-calls) | Route the fallback fetch through the retried runner, and move a local ancestry check off the network runner? | Do both as separate optional steps after step 8; fix the fetch message; decline the ancestry move first. | medium | agreed |  |
| [GIT-Q10](git-probes.md#git-q10-vocabulary-git-probe-and-the-third-answer) | Add 'Git probe' to CONTEXT.md, and which word is canonical for a probe's third answer? | Add the entry with 'inconclusive', rename both UNKNOWN enums before step 5, and state callers own the policy. | medium | amended it |  |
| [GIT-Q11](git-probes.md#git-q11-architecture-decision-record-for-typed-git-probes) | Write an ADR recording typed three-valued probes, caller-owned third answers, no push retry, and the scope boundary? | Write it with all four decisions, wording the push rule as no transport retry while allowing bounded policy re-pushes. | high | amended it |  |
| [GIT-Q12](git-probes.md#git-q12-three-valued-has-origin-probe) | Add a three-valued has-origin probe as a follow-up, and does any has-origin caller need fixing now? | Schedule the probe after step 20 at normal priority; file the HEAD base fallback as its own issue now. | medium | amended it | yes |
| [GIT-Q13](git-probes.md#git-q13-flat-public-wrappers-and-the-orphan-redispatch-cap) | Keep the four flat public wrappers as policy-carrying names, or plan a migration round to three-valued answers? | Keep the names, record in the ADR, and file the orphan redispatch cap misreading a failed probe as a defect. | medium | amended it |  |
| [GIT-Q14](git-probes.md#git-q14-shrink-only-guard-on-inline-probe-argv) | Add a shrink-only AST guard counting the four probe argv shapes outside git_probes.py, and where? | Add the guard as its own PR right after step 12, separate from step 20. | high | agreed |  |
| [GIT-Q15](git-probes.md#git-q15-collect-gate-exemption-for-characterization-tests) | Approve the collect-gate exemption per step for retired characterization leaves, or require relocation by name? | Name leaves by site and fault, relocate in every step, and exempt once in step 20 for true deletions. | high | agreed |  |
| [GIT-Q16](git-probes.md#git-q16-sequencing-against-two-other-worktreepy-candidates) | Which lands first among git probes, the create_worktree restructuring and the writer-verdict candidate, all editing worktree.py? | Land the inline fixes and probe steps 1 to 7 first, for conflict avoidance; pause if another candidate is urgent. | medium | amended it | yes |
| [GIT-A1](git-probes.md#git-a1-step-7s-non-integer-count-reading) | Step 7 turns a non-integer recovery count from a ValueError into 'no commits'; accept or change step 7? | Land the recovery count fix inline first; otherwise make step 7 map non-integer counts to 'has commits'. | high | agreed |  |
| [GIT-A2](git-probes.md#git-a2-fix-the-confirmed-defects-inline-before-the-migration) | Fix the reset guard fail-open and recovery count reading inline now, before and regardless of the migration? | File both inline now with regression tests, also file the HEAD fallback and redispatch-cap defects, and drop steps 13-14. | high | agreed |  |
| [GIT-A3](git-probes.md#git-a3-assigning-the-adr-number) | Three proposals claim ADR-0011; how is the ADR number assigned? | Assign the next free ADR number at merge time and edit step 3 to say so. | high | agreed |  |

### Fleet registry and Lane (15)

Full entries: [`fleet-registry-lane.md`](fleet-registry-lane.md).

| ID | Decision | Recommendation | Confidence | Second reviewer | Needs a fact from you |
|---|---|---|---|---|---|
| [FRL-Q1](fleet-registry-lane.md#frl-q1-rootless-registry-entry-becomes-a-stale-entry) | Should a registry entry with no repo_root become a stale, prunable entry instead of meaning the cwd? | Approve step 5 as stale and prunable; also fix heartbeat load_repos and keep the retirement sweep reporting rootless as blocked. | high | amended it | yes |
| [FRL-Q2](fleet-registry-lane.md#frl-q2-blank-state_dir-in-the-live-count-walker) | Should a blank state_dir in the live-count walker be skipped and reported, or derived from repo_root and config? | Derive the state dir via runtime_paths when blank; skip and report only if the derived directory is missing. | medium | agreed | yes |
| [FRL-Q3](fleet-registry-lane.md#frl-q3-one-meaning-for-a-relative-config_path) | Should a relative config_path in fleet.json resolve against repo_root for registry readers instead of the cwd? | Anchor at repo_root where registry entries are read, never in config_layer_paths; land before or inside step 8. | high | amended it | yes |
| [FRL-Q4](fleet-registry-lane.md#frl-q4-read-only-fleet-commands-honour-config_path-and-fleet-dir) | Should read-only fleet commands load the recorded config_path and pass fleet_dir_override into OrchestratorApp? | Approve step 8 separately from step 7, conditional on passing an anchored config_path. | high | amended it |  |
| [FRL-Q5](fleet-registry-lane.md#frl-q5-non-mapping-repos-field-is-an-empty-registry) | Should a non-mapping repos field mean zero repos for readers and a fresh file for writers? | Approve step 3 with a warning, report UNREADABLE in parse_registry, and harden heartbeat load_repos separately. | high | amended it |  |
| [FRL-Q6](fleet-registry-lane.md#frl-q6-glossary-terms-and-whether-lane-covers-the-reap-sweep) | Which glossary terms to add, and should Lane widen to cover the reap sweep? | Add six terms with Retired repo replacing the compound; keep Lane narrow and drop LaneMode.REAP. | medium | agreed |  |
| [FRL-Q7](fleet-registry-lane.md#frl-q7-collect-only-gate-exemption-for-deletion-prs) | Will you apply the collect-gate-exempt label to test-deletion PRs in this migration? | Apply it only to deletion-only PRs listing removed leaf names; re-check waived findings each head; remove after merge. | high | agreed | yes |
| [FRL-Q8](fleet-registry-lane.md#frl-q8-transitional-late-binding-and-ownership-of-step-13) | Is transitional late binding acceptable, and who owns step 13 that removes it? | Accept it strict; step-12 owner files and owns step 13; ratchet late_bound_ports call sites plus a shrinking file allowlist. | medium | amended it | yes |
| [FRL-Q9](fleet-registry-lane.md#frl-q9-keep-retirement-derivations-separate-with-a-parity-test) | Should the retirement derivations be unified or kept separate? | Keep them separate; add a parity test in step 14 covering or explicitly excluding the heartbeat derivation. | high | amended it |  |
| [FRL-Q10](fleet-registry-lane.md#frl-q10-sequencing-against-mikado-and-the-adr-for-the-opener) | How to sequence against the Mikado program and scheduler, and is an ADR wanted for the opener? | Start steps 1 to 9 now, pre-check conflicts before steps 10 to 13, ADR in step 12 numbered at merge. | medium | amended it | yes |
| [FRL-Q11](fleet-registry-lane.md#frl-q11-release-the-lane-lock-on-baseexception) | Should a failed Lane open release the per-repo lock on BaseException or only Exception? | Release on BaseException and re-raise, matching the fleet process lock precedent. | high | agreed |  |
| [FRL-Q12](fleet-registry-lane.md#frl-q12-registry-readers-left-outside-the-shared-parser) | Should the hook, dashboard, foreman and heartbeat registry readers adopt the shared parse_registry? | Convert only the foreman later; fix the hook, foreman YAML error and heartbeat reader locally now. | medium | amended it |  |
| [FRL-A1](fleet-registry-lane.md#frl-a1-land-the-defect-fixes-before-the-refactor-decision) | Should the confirmed defect fixes land now as standalone PRs, separate from the refactor decision? | Split the plan: land the fix track now with pins, decide the structural refactor afterwards. | high | agreed | yes |
| [FRL-A2](fleet-registry-lane.md#frl-a2-one-bad-repo-config-crashes-the-read-only-fleet-commands) | Should read-only fleet commands turn one repo's malformed config into an error row instead of crashing? | Widen the per-repo handler to except Exception in all three commands, pinned, before step 7. | high | amended it |  |
| [FRL-A3](fleet-registry-lane.md#frl-a3-merge-preflight-hook-fails-open-on-a-damaged-registry) | Should the merge preflight hook deny merges when fleet.json repos, entries or roots are malformed? | Return None for non-mapping repos, non-mapping entries and non-string or blank roots, in a standalone PR. | high | amended it |  |

### Rework launch decision (16)

Full entries: [`rework-launch-decision.md`](rework-launch-decision.md).

| ID | Decision | Recommendation | Confidence | Second reviewer | Needs a fact from you |
|---|---|---|---|---|---|
| [RLD-Q1](rework-launch-decision.md#rld-q1-allow-the-collect-gate-exemption-to-retire-13-tests) | Apply the collect-gate-exempt label so step 6 can delete 13 end-to-end Rework tests restated as table rows? | Decline the label and skip step 6; revisit only the four dry-run mirrors once parity covers them. | high | agreed | yes |
| [RLD-Q2](rework-launch-decision.md#rld-q2-stop-the-sweep-restore-double-stamping-redispatch_at) | Keep the sweep restore's second redispatch_at stamp per launch-and-death cycle, or count each cycle once? | Pin it in step 2, then file a fix dropping the restore stamp and rewriting the pinned tests at :394 and :504. | medium | amended it | yes |
| [RLD-Q3](rework-launch-decision.md#rld-q3-order-of-no-op-and-death-loop-cap-checks) | Which order should no-op and death-loop cap checks use when both tallies exceed the cap? | Pin both orders now; after worker_death_loop reset also pops redispatch_at, unify on death-loop first. | medium | agreed |  |
| [RLD-Q4](rework-launch-decision.md#rld-q4-windowed-death-tally-in-the-sweep-restore) | Should the sweep restore compare windowed deaths, and stop the throttle arm writing windowed deaths back? | Fix both in one PR after step 2: compare windowed, persist raw, write deaths only when credited. | medium | amended it |  |
| [RLD-Q5](rework-launch-decision.md#rld-q5-throttle-death-escalating-at-the-no-open-pr-reclaim) | Should a provider-throttle death at the no-open-PR reclaim still escalate when stored history exceeds the cap? | Change it after step 3: escalate only on immediate or non-throttle over-cap deaths; add the test row. | high | agreed |  |
| [RLD-Q6](rework-launch-decision.md#rld-q6-persisting-the-pre-review-routes-comparison-stamp) | Should the pre-review route persist its comparison stamp when it does not escalate? | Keep not persisting; model the site as a BEFORE comparison and keep the stamped list for Escalation only. | high | agreed |  |
| [RLD-Q7](rework-launch-decision.md#rld-q7-clock-source-for-restart-intensity-windows) | Keep wall-clock window starts, or move Restart intensity window reads to the Host port clock? | Keep the wall clock; any later move is its own issue after step 11 with a FakeClock test audit. | high | agreed |  |
| [RLD-Q8](rework-launch-decision.md#rld-q8-meaning-of-max_auto_redispatch-set-to-zero) | What should max_auto_redispatch 0 mean for Rework, given every candidate now escalates as dispatch_blocked_environment? | Pin and document that 0 disables automatic Rework; do not file the drafted guard; fix only if a live config uses 0. | medium | amended it | yes |
| [RLD-Q9](rework-launch-decision.md#rld-q9-fix-the-fresh-dry-runs-dispatch-blocked-overreport) | Approve making the fresh dispatch dry-run exclude dispatch-blocked issues, and land it before or after step 9? | Land a standalone fix first, passing the operator-claim set too; treat step 9 as optional dedup. | high | agreed | yes |
| [RLD-Q10](rework-launch-decision.md#rld-q10-collapse-the-three-cap-escalation-write-blocks-later) | Should a later round fold the three cap Escalation write blocks into a shared apply step? | Stop at classification plus remedy requests; reconsider only after steps 5 and 8 run in production. | high | agreed |  |
| [RLD-Q11](rework-launch-decision.md#rld-q11-tighten-write-gate-baselines-before-the-refactor) | Approve step 0, lowering write-gate baselines to 20 and 25 before any other step? | Approve and land step 0 first as its own PR with an audit-trail comment in each baseline. | high | agreed | yes |
| [RLD-Q12](rework-launch-decision.md#rld-q12-glossary-entry-and-adr-for-the-cap-owner) | Add 'remedy' to CONTEXT.md, and how to record and enforce the single Restart intensity owner? | Skip the glossary entry; add an ADR in step 3 and a guard test in step 7 or 8. | medium | amended it |  |
| [RLD-Q13](rework-launch-decision.md#rld-q13-hold-concurrent-rework-work-during-steps-4-and-5) | Land steps 4 and 5 back to back behind a Dependency gate, or let other Rework PRs interleave? | Chain steps 4 and 5, holding only issues touching the two classification loops; interleave everything else. | high | agreed | yes |
| [RLD-A1](rework-launch-decision.md#rld-a1-proceed-with-the-whole-round-or-a-staged-half) | Accept all migration steps 0 to 11, or only steps 0 to 3 now with 4 and 5 conditional? | Accept steps 0 to 3 and defect fixes now; make steps 4 and 5 conditional on reading the pins. | medium | agreed | yes |
| [RLD-A2](rework-launch-decision.md#rld-a2-which-confirmed-defects-to-file-and-when) | Which confirmed Restart intensity defects to file as separate issues, and when relative to the refactor? | File raw-tally plus throttle-write as one issue, four others separately after step 2; replace the cap-0 draft. | medium | amended it | yes |
| [RLD-A3](rework-launch-decision.md#rld-a3-rename-reworkdecision-before-step-4) | Rename the design's ReworkDecision type and drop 'outcome' before step 4? | Rename ReworkDecision, for example ReworkLaunchPlan; allow 'outcome' only where it cannot mean Verdict or Worker fate. | medium | amended it |  |

### Local merge gate (17)

Full entries: [`local-merge-gate.md`](local-merge-gate.md).

| ID | Decision | Recommendation | Confidence | Second reviewer | Needs a fact from you |
|---|---|---|---|---|---|
| [LMG-Q1](local-merge-gate.md#lmg-q1-per-kind-relaunch-caps-or-one-combined-cap) | Keep three per-kind relaunch caps (3 orphan, 3 resync, 2 infra) or add one combined relaunch bound per gate episode. | Keep per-kind caps and correct the doc to 8 relaunches, at most 9 runs; add a derived sum cap only if events.db shows alternation. | medium | agreed | yes |
| [LMG-Q2](local-merge-gate.md#lmg-q2-remaining-counter-resets-close-here-or-file-separately) | Close the three remaining counter-reset routes in this work, or pin them in step 1 and file separate issues. | Pin in step 1; file a terminal-edge reset issue naming the stale pairing as a resync, plus an attach-failure Event issue. | high | amended it | yes |
| [LMG-Q3](local-merge-gate.md#lmg-q3-unescalate-also-resets-resync-and-orphan-counters) | Add resync and orphan counters to UNESCALATE_PR_RESET_FIELDS alongside the infra counter. | Add both counters in the LMG-A1 PR; add no local_merge_error entry to the reason map. | high | agreed |  |
| [LMG-Q4](local-merge-gate.md#lmg-q4-redesign-end-state-how-far-to-go) | How far the redesign goes: full end state (steps 1 to 12), stop after step 8, or stop after step 6. | Approve LMG-A1 and steps 1 to 6; rewrite slow tests after step 1; decide 7 and 8 after pins; defer 9 to 11. | medium | amended it | yes |
| [LMG-Q5](local-merge-gate.md#lmg-q5-module-deletions-versus-the-collect-only-gate) | Handle module deletions in the collect-only gate with retired skipped ids or the collect-gate-exempt label per PR. | Use retired skipped ids, do not batch, and fix the stale _RETIRED_MODULES mentions in the same PR. | high | agreed |  |
| [LMG-Q6](local-merge-gate.md#lmg-q6-rewrite-seven-slow-tests-onto-fakes) | Rewrite seven slow real-process gate tests onto fakes, and which real-process tests must stay real. | Rewrite the seven after step 1, keep 18 real, and land the direct scrub test before rewriting :538. | high | amended it |  |
| [LMG-Q7](local-merge-gate.md#lmg-q7-suite-launch-as-a-new-host-port) | Make the suite launch a new Host port, and whether its Real catches every exception per ADR-0009. | Add no port now; any future port's Real catches everything and its Fake scrubs the three artifacts. | high | agreed |  |
| [LMG-Q8](local-merge-gate.md#lmg-q8-glossary-terms-for-the-merge-gate) | Add local merge gate, gate claim, gate episode, relaunch counters and green pairing to CONTEXT.md. | Add three entries with the other two defined inside Local merge gate, as a parallel docs-only PR. | medium | agreed |  |
| [LMG-Q9](local-merge-gate.md#lmg-q9-gate-escalation-routing-and-the-dead-merge_alert-argument) | File the gate Escalation routing and the dead merge_alert argument as issues, and in what shape. | File one issue routing through _escalate_issue(pr_number=...) that deletes the dead merge_alert argument first. | high | amended it | yes |
| [LMG-Q10](local-merge-gate.md#lmg-q10-adr-for-the-gate-package-and-frozen-keys) | Write an ADR for the gate package shape, carried counters and frozen claim keys. | Skip the ADR now; put the rationale in the codec docstring and key-shape test message; write one if steps 9 to 11 run. | medium | agreed |  |
| [LMG-Q11](local-merge-gate.md#lmg-q11-register-the-result-reused-event-kind-at-info) | Register Event kind local_merge_gate_result_reused at level info now rather than at step 9. | Add its info level file now as its own small issue, before or with the scanner fix. | high | agreed |  |
| [LMG-Q12](local-merge-gate.md#lmg-q12-sequencing-against-other-local-path-work) | Order the gate work against reviewer-claim, the transaction helper and git-probes, and whether to quiet gate files. | Land LMG-A1 then steps 1 to 6 with reviewer-claim in parallel; hold the transaction helper; quiet files only for 7 and 8. | medium | amended it | yes |
| [LMG-Q13](local-merge-gate.md#lmg-q13-linux-supervisor-support-and-unreaped-runners) | Treat Linux and macOS as supported supervisor platforms although an unreaped runner reads as alive. | Support POSIX; make _wait_pid_dead reap before probing in an issue before step 1; leave is_pid_alive unchanged. | medium | agreed | yes |
| [LMG-A1](local-merge-gate.md#lmg-a1-ship-the-counter-fix-now-standalone) | Fix the relaunch counter defect now as a minimal standalone PR instead of after doc steps 1 to 4. | Ship it now with a new test file, a shared scrubbing fake launch, the reuse-settle carry and LMG-Q3 fields. | high | amended it |  |
| [LMG-A2](local-merge-gate.md#lmg-a2-file-the-side-defects-as-separate-issues) | Which side defects to file now as one-PR issues, and in what order. | File all in the stated order, scoping the scanner fix to honour explicit levels and folding merge_alert into routing. | high | amended it |  |
| [LMG-A3](local-merge-gate.md#lmg-a3-correct-the-design-doc-before-acceptance) | Amend the design doc's four factual slips before the first Worker issue is cut from it. | Amend once with the four corrections plus the LMG-Q4 and LMG-A1 decisions and scanner scope. | high | agreed |  |
| [LMG-D1](local-merge-gate.md#lmg-d1-attach-failure-on-relaunch-escalate-or-carry-counters) | When a gate relaunch cannot attach a worktree, escalate it or keep retrying with counters carried to terminal edges. | Escalate attach failures on relaunches only with local_merge_error; keep first-launch attach failures as retries. | medium | not reviewed | yes |

### Reconcile read-only (16)

Full entries: [`reconcile-readonly.md`](reconcile-readonly.md).

| ID | Decision | Recommendation | Confidence | Second reviewer | Needs a fact from you |
|---|---|---|---|---|---|
| [REC-Q1](reconcile-readonly.md#rec-q1-launch-stall-tripwire-follows-the-watchdog-master-switch) | Should the launch-stall Tripwire, once in the Supervisor, obey watchdog.enabled, run regardless, or get its own switch? | Follow watchdog.enabled; gate step 7 on confirming no Devin repo runs with watchdog off; add the RUNBOOK Tripwire row. | medium | agreed | yes |
| [REC-Q2](reconcile-readonly.md#rec-q2-bound-the-launch-stall-row-to-the-launch-window) | Before per-pass sampling, raise launch_stall_grace_minutes or bound the launch-stall row to the launch window? | Keep the 5 minute grace and fire only while Sidecar log age is at most watchdog.stall_minutes. | medium | amended it | yes |
| [REC-Q3](reconcile-readonly.md#rec-q3-accept-the-hand-off-delay-after-a-launch-stall-kill) | After a Supervisor launch-stall kill, accept up to 15 minutes before Ready, reap in the stalled sweep, or special-case confirmed-dead? | Accept the delay, provided REC-A1 lands before step 5. | medium | agreed | yes |
| [REC-Q4](reconcile-readonly.md#rec-q4-charlie-mop-up---fix-adopts-dead-worker-sweep-disposition) | May charlie mop-up --fix adopt dead-worker sweep disposition and drop the five Worker reconcile drift kinds and eight keys? | Accept after confirming no outside consumer; note new dashboard and attempt_resume effects in the step 6 PR. | high | agreed | yes |
| [REC-Q5](reconcile-readonly.md#rec-q5-read-only-reconcile-stops-previewing-worker-repairs) | Accept that read-only and dry-run Reconcile no longer preview dead or launch-stalled Worker repairs, or build a preview? | Accept the loss, point operators to charlie roll-call, and file no preview follow-up unless asked. | high | amended it | yes |
| [REC-Q6](reconcile-readonly.md#rec-q6-land-the-requeue-cap-lock-fix-now-standalone) | Land step 3, the requeue-cap check reading the State cache in hand, now as its own issue? | Land it now standalone, add a test under the held lock, then watch aviator_stale_blocked re-adds. | high | agreed |  |
| [REC-Q7](reconcile-readonly.md#rec-q7-evidence-based-soak-between-steps-5-and-7) | How long, and on what evidence, should step 5 soak before step 7 removes Reconcile's launch-stall kill? | Soak at least 7 days; record every old-block kill; exit on events.db evidence scoped to watchdog-enabled repos. | medium | amended it | yes |
| [REC-Q8](reconcile-readonly.md#rec-q8-one-batched-deletion-pr-under-one-exemption) | Should all test-leaf removals go into one batched step 8 PR under one collect-only exemption? | Batch in one PR, first confirming step 9's flag-pinning tests keep their names, else move them into step 8. | high | amended it | yes |
| [REC-Q9](reconcile-readonly.md#rec-q9-stop-after-step-11-and-order-against-other-designs) | Stop after step 11 or continue through steps 12 and 13, and how to order against other December designs? | Stop after step 11, park 12 and 13, and serialize with gh-argv-edge, adapter-launch-phases and rework-launch-decision. | medium | agreed | yes |
| [REC-Q10](reconcile-readonly.md#rec-q10-validate-wedge-bindings-against-the-rounds-issue-snapshot) | Keep the wedge detector's fail-open open-issue validator, or validate against the round's issue snapshot? | Validate against the OPEN-filtered snapshot as its own small step right after step 11. | high | agreed |  |
| [REC-Q11](reconcile-readonly.md#rec-q11-glossary-terms-and-the-dead_workers_reaped-key) | Which glossary terms should CONTEXT.md gain, and should the new result key be dead_workers_reaped? | Add Dead-worker sweep (defined by disposition ownership) and Launch stall, extend Supervisor, use dead_workers_reaped. | medium | amended it |  |
| [REC-Q12](reconcile-readonly.md#rec-q12-record-an-adr-numbered-at-merge-time) | Record the outcome as an ADR, and number it ADR-0011? | Record a new ADR numbered at merge time, landed in the step 7 PR. | high | agreed | yes |
| [REC-A1](reconcile-readonly.md#rec-a1-reconcile-backstop-skips-issues-that-still-have-a-sidecar) | Should issue_active_label_no_open_pr skip issues with any Sidecar and land before step 5? | Pull it forward as its own issue before step 5, skipping issues with any Sidecar, with a reap test. | medium | agreed |  |
| [REC-A2](reconcile-readonly.md#rec-a2-correct-operator-docs-in-the-step-that-changes-behaviour) | Which PRs correct the false read-only claims and add the launch stall to the RUNBOOK Tripwire table? | Correct each doc in the step that makes it true: steps 4, 5 (including table header), 6 and 11. | high | amended it |  |
| [REC-A3](reconcile-readonly.md#rec-a3-file-the-two-live-defects-now-independent-of-the-design) | File the read-only mutation and state-lock defects as standalone issues now, regardless of the rest of the design? | File both now: step 3 alone, and step 4 with passing host-effects assertions and default True. | high | agreed |  |
| [REC-D1](reconcile-readonly.md#rec-d1-dry-run-repo-pass-stops-reporting-launch-stalls) | Once dry-run Reconcile stops killing, may a dry-run periodic Repo pass stop reporting launch stalls? | Accept the quieter dry-run report, as the drafted issue's Change implements. | medium | not reviewed | yes |

### Adapter launch phases (14)

Full entries: [`adapter-launch-phases.md`](adapter-launch-phases.md).

| ID | Decision | Recommendation | Confidence | Second reviewer | Needs a fact from you |
|---|---|---|---|---|---|
| [ADP-Q1](adapter-launch-phases.md#adp-q1-keep-call-time-reach-back-to-adapter-globals-during-extraction) | Reach Adapter worktree globals at call time during extraction, or retarget test patch sites inside the extraction PRs? | Accept call-time reach-back; file steps 12 and 14 before step 3 merges and land the source-scan guard in step 3. | high | agreed |  |
| [ADP-Q2](adapter-launch-phases.md#adp-q2-keep-record_failure-as-the-fate-side-writer-interface) | Keep AdapterFateProfile.record_failure as the fate-side writer interface, or remove it later for a view-kind call? | Keep record_failure, schedule no removal, and add a test that record_failure is None exactly when sidecar is None. | high | agreed |  |
| [ADP-Q3](adapter-launch-phases.md#adp-q3-apply-the-collect-gate-exemption-twice-steps-kept-separate) | Apply the collect-gate exemption for steps 11 and 15 separately, or merge them; how does step 14 avoid a third? | Apply it twice; add an empty _RETIRED_MODULES list now and have step 14 append to it and _RETIRED_LIVENESS_MODULES. | high | amended it | yes |
| [ADP-Q4](adapter-launch-phases.md#adp-q4-approve-the-four-named-behaviour-changes-individually) | Approve or reject four behaviour changes: shared head_sha text, Devin Reviewer seeding, start-time read placement, universal terminal-record gate? | Approve all four as separate PRs; keep the gate fail-open and land it after step 7. | high | agreed | yes |
| [ADP-Q5](adapter-launch-phases.md#adp-q5-keep-the-launch-info-logger-and-fix-its-adapter-label) | Keep the launch INFO line on its loggers, and log adapter_kind for api and opencode now or at step 16? | Keep the loggers; log adapter_kind now, before step 5, budgeted as one added line, and fix the census comment. | high | amended it | yes |
| [ADP-Q6](adapter-launch-phases.md#adp-q6-fix-the-post-spawn-no-sidecar-gap-after-phase-2) | File the live-process-with-no-Sidecar defect separately, and fix it before phase 2 or once after step 8? | File it now and fix it once in complete_launch after step 8, rewriting the drafted issue accordingly. | medium | amended it | yes |
| [ADP-Q7](adapter-launch-phases.md#adp-q7-add-three-launch-artefacts-to-the-contextmd-glossary) | Which of Terminal record, Writer marker, Review checkout and Launch phase become CONTEXT.md terms? | Add the three artefacts with their code aliases in a docs PR before step 3; leave out Launch phase. | medium | amended it |  |
| [ADP-Q8](adapter-launch-phases.md#adp-q8-place-the-launch-phases-in-an-adapter_launch-package) | Place the phases in an adapter_launch package with root sidecar_failure.py, or in two root modules? | Accept the package; importers use relative or dotted imports and land in the same PR. | medium | agreed |  |
| [ADP-Q9](adapter-launch-phases.md#adp-q9-keep-the-fate-side-writer-as-one-function) | Build the fate-side writer as a pure decide table, or keep one function tested with tmp_path? | Keep one function backed by the step 9 matrix and unit-test _harness_auth_allowed directly. | medium | agreed |  |
| [ADP-Q10](adapter-launch-phases.md#adp-q10-run-this-round-before-the-typed-reviewer-request) | Run steps 1 to 15 before or after the typed Reviewer request and any worktree failures-as-values change? | Run steps 1 to 15 first, keep step 16 after the typed request, and never interleave git-probes steps 13, 15, 18. | medium | said only you can call it | yes |
| [ADP-Q11](adapter-launch-phases.md#adp-q11-draft-the-step-16-adr-when-that-round-opens) | Draft the step 16 ADR now, or when that round opens? | Draft it when the step 16 round opens and note the deferral in the design status section. | high | agreed |  |
| [ADP-A1](adapter-launch-phases.md#adp-a1-file-the-small-launch-defects-ahead-of-extraction) | Which defects found in launch code become standalone issues, and when does each land relative to the steps? | File INFO-line, counter-catch and retired-list fixes before steps 5, 4 and 14; fix post-spawn after step 8. | high | amended it |  |
| [ADP-A2](adapter-launch-phases.md#adp-a2-share-the-claude_codepy-line-headroom-and-reorder-step-13) | How do PRs share claude_code.py's 2-line headroom under the 1800 mark, and where does step 13 go? | Keep the mark, share the 2-line budget, order step 13 before step 10, and make lowering mandatory in the doc. | high | amended it |  |
| [ADP-D1](adapter-launch-phases.md#adp-d1-abort-or-keep-a-worker-whose-post-spawn-step-fails) | When the Sidecar write or watcher start fails after spawn, stop the Worker and fail, or keep it unrecorded? | Abort on a Sidecar-write failure; log a watcher-start failure and continue with the Sidecar written. | medium | not reviewed |  |

### gh-argv edge (16)

Full entries: [`gh-argv-edge.md`](gh-argv-edge.md).

| ID | Decision | Recommendation | Confidence | Second reviewer | Needs a fact from you |
|---|---|---|---|---|---|
| [GH-Q1](gh-argv-edge.md#gh-q1-which-client-charlie-work-hands-to-ci_fleet) | Once run leaves GitHubLike, which object does charlie-work hand ci_fleet to satisfy its one-method GitHubClient protocol? | Build a dedicated edge client behind ci_fleet_client(), in two shapes per GH-A1, with a permanent hand-off census test. | high | agreed | yes |
| [GH-Q2](gh-argv-edge.md#gh-q2-whether-refusing-ci_fleets-runner-token-mints-is-intended) | Is charlie-work's refusal of ci_fleet's two runner token-mint POSTs intended, or a defect to fix? | Treat it as a defect; accept exactly the two mint routes on a provisioning-only client, never cached or logged. | high | agreed | yes |
| [GH-Q3](gh-argv-edge.md#gh-q3-keep-the-gh-shaped-githubrunresult-as-the-value-convention) | Keep the gh-shaped GitHubRunResult and its rendering as the value convention, deferring its retirement to a separate candidate? | Keep it; record retiring GitHubRunResult as a separate candidate and state it in step 15's ADR addendum. | high | agreed |  |
| [GH-Q4](gh-argv-edge.md#gh-q4-per-operation-error-conventions-or-one-failure-type) | Should new operations keep per-site error conventions (value, none, rows) or adopt one uniform failure type? | Keep per-site conventions with a table-driven contract test that treats MagicMock or None as failure for value and rows. | medium | agreed |  |
| [GH-Q5](gh-argv-edge.md#gh-q5-adr-0006-addendum-plus-a-new-edge-client-adr) | Record removing run as an ADR-0006 addendum, a new ADR, or split between the two? | Split: addendum to ADR-0006 for run's removal, new short ADR for the edge client, pointer from ADR-0002. | medium | agreed |  |
| [GH-Q6](gh-argv-edge.md#gh-q6-approve-three-behaviour-changes-in-steps-6-9-13) | Approve step 6 RunListRead reclaim listing, step 9 per-worktree decline, and step 13 doctor field-list row changes? | Approve all three, on condition that every non-valid doctor probe verdict renders as a failing row. | high | amended it | yes |
| [GH-Q7](gh-argv-edge.md#gh-q7-give-localfilegithub-the-new-members-through-null-mixins) | Give LocalFileGitHub the new members through null mixins per sub-protocol, or in-class with budget near 69? | Use null mixins, one per sub-protocol holding only null answers, with one bump in step 11 returned in step 15. | high | agreed |  |
| [GH-Q8](gh-argv-edge.md#gh-q8-add-workflow-run-and-edge-client-to-contextmd) | Which of Workflow run, Listing and Edge client enter CONTEXT.md, and what is the accessor called? | Add Workflow run and Edge client, not Listing, and rename the accessor to ci_fleet_client(). | medium | agreed |  |
| [GH-Q9](gh-argv-edge.md#gh-q9-ship-opscript-fake-scripting-inside-step-3) | Ship OpScript in step 3 scoped to new operations, or land general FakeGitHub scripting first? | Ship OpScript in step 3 in tests/_fakes_github_ops.py, documented as the seed for later general scripting. | medium | agreed | yes |
| [GH-Q10](gh-argv-edge.md#gh-q10-janitor-gate-external-api-arm-once-run-is-gone) | Delete, replace, or keep the Janitor gate's .run(["api", ...]) arm once run is gone? | Keep the arm and add one matching RestRequest, GraphQLRequest.of, JsonRead, RunListRead and CliRequest construction, before step 4. | medium | amended it | yes |
| [GH-Q11](gh-argv-edge.md#gh-q11-schedule-a-first-tranche-not-all-15-steps) | Schedule all 15 steps now, or a first tranche and decide steps 8 to 15 later? | Schedule steps 1, 2, 3, 7, 4, 5, 6 first; file defect fixes and janitor arm independently now. | medium | agreed | yes |
| [GH-A1](gh-argv-edge.md#gh-a1-read-only-client-for-allocation-minting-client-for-provisioning) | Should every ci_fleet hand-off get one token-minting client, or only provisioning sites, with allocation read-only? | Use two distinct accessors or types: read-only for allocation and observation, minting only at provisioning and scale-down sites. | high | agreed |  |
| [GH-A2](gh-argv-edge.md#gh-a2-pull-the-ci_fleet-edge-client-ahead-of-steps-4-to-6) | Land the ci_fleet edge client (step 7) right after step 3, ahead of steps 4 to 6? | Reorder to 1, 2, 3, 7, then 4, 5, 6; land a minimal standalone mint fix if needed sooner. | high | agreed |  |
| [GH-A3](gh-argv-edge.md#gh-a3-fix-the-allow_failure-slug-resolution-raise-standalone-now) | Fix GitHub.run(allow_failure=True) raising on an unresolvable repo slug standalone now, or leave it to step 9? | File and fix it now in run_legacy, returning a guard-worded failure value; keep raising without allow_failure. | high | agreed | yes |
| [GH-A4](gh-argv-edge.md#gh-a4-rewrite-two-vacuous-run-patching-protocol-tests-now) | Rewrite the two vacuous class-level GitHub.run patch tests now, or wait for step 14? | File a test-only issue now rewriting both l06 and l07 tests on make_github with scripted responses. | high | amended it |  |
| [GH-D1](gh-argv-edge.md#gh-d1-doctor-rows-after-a-failed-probe-target-lookup) | When doctor's probe-target lookup fails, are the three dependent field-list rows failing findings or passing warnings? | Report them as failing rows naming the lookup error; keep 'no PR available' only for successful empty lists. | medium | not reviewed | yes |

### Reviewer claim (13)

Full entries: [`reviewer-claim.md`](reviewer-claim.md).

| ID | Decision | Recommendation | Confidence | Second reviewer | Needs a fact from you |
|---|---|---|---|---|---|
| [RC-Q1](reviewer-claim.md#rc-q1-name-the-claim-concept-in-contextmd) | Name the claim concept in CONTEXT.md as "Reviewer claim" or "Review claim", plus "Claimable". | Adopt "Review claim" and "Claimable" in step 1; rename design package and test file names before step 2 merges. | medium | agreed | yes |
| [RC-Q2](reviewer-claim.md#rc-q2-record-the-claim-policy-in-a-new-adr) | Record the one-owner claim policy in a new ADR or as an amendment to ADR-0009. | Write a new ADR in the step 9 PR; fix ADR-0009's quota bullet now, naming only the backoff half as false. | high | amended it |  |
| [RC-Q3](reviewer-claim.md#rc-q3-local-path-quota-consequence-for-issue-2089) | For #2089, add the reviewer quota gate to the Local path, keep LEDGER_ONLY, or defer past step 10. | Keep LEDGER_ONLY declared; decide #2089 item 1 after step 3; add only a review_quota_exhausted Event if visibility is wanted. | medium | agreed | yes |
| [RC-Q4](reviewer-claim.md#rc-q4-which-local-path-behaviour-changes-steps-11-to-17) | Which Local path behaviour changes to accept among steps 11 to 17. | Accept 11 to 14; ship 15 and additive 17 keys now; decline 16 and 17 as written; drop step 13 overrides accordingly. | medium | amended it | yes |
| [RC-Q5](reviewer-claim.md#rc-q5-which-dispatcher-adopts-the-apply-shell-first) | Whether the Local path or the PR path adopts the shared apply shell first. | Adopt on the Local path first; coordinate step 10 by holding other work that edits dispatch_reviews. | high | agreed | yes |
| [RC-Q6](reviewer-claim.md#rc-q6-retire-redundant-end-to-end-tests-later) | Whether redundant end-to-end tests may be retired under the collect-gate-exempt Escape hatch, and when. | Retire only after step 18, one family per PR, each mapped to table rows, never the regression files. | high | agreed | yes |
| [RC-Q7](reviewer-claim.md#rc-q7-make-the-claim-write-ownership-guard-a-hard-ratchet) | Whether the per-file claim-write ownership guard is a hard ratchet from step 4 or advisory. | Make it hard from step 4, pinned exactly both ways like the harness-name branch ratchet. | high | amended it |  |
| [RC-Q8](reviewer-claim.md#rc-q8-sequence-against-neighbouring-launch-and-classification-work) | Sequence this plan against typed Reviewer launch request and dead-Reviewer classification work. | Land this plan first; classification after step 6, typed request after step 10; land steps 1 to 3 now. | medium | agreed | yes |
| [RC-A1](reviewer-claim.md#rc-a1-assign-adr-numbers-at-merge-time) | Decide which of several design docs gets ADR-0011. | Assign ADR numbers at merge time; edit all four docs naming ADR-0011 to say next free number. | high | amended it |  |
| [RC-A2](reviewer-claim.md#rc-a2-checkpoint-after-step-3-before-approving-the-rest) | Approve all 18 steps now or only steps 1 to 3 with a later go or no-go. | Approve steps 1 to 3 and standalone fixes now; decide steps 4 onward after the parity table lands. | medium | agreed | yes |
| [RC-A3](reviewer-claim.md#rc-a3-fix-two-local-path-defects-now) | Fix the ignored Local process cap and zero-launch review_dispatch Event now instead of at steps 15 and 17. | File and fix both now, budgeting for the local_lanes.py 1600 line mark. | high | amended it | yes |
| [RC-D1](reviewer-claim.md#rc-d1-count-basis-for-the-local-process-cap) | Whether the Local process cap clamps against live Reviewer sessions or the existing claim-field in_flight count. | Clamp the existing claim-based capacity check by max_local_review_processes; rewrite the drafted Change accordingly. | medium | not reviewed |  |
| [RC-D2](reviewer-claim.md#rc-d2-where-to-fix-the-zero-launch-review_dispatch-rollup) | Fix the zero-launch rollup at the Event writer, the rollup reader, or by excluding Local Events. | Add launched, failed and quota_hit to the Local payload, keeping today's cadence. | high | not reviewed |  |
