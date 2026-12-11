# Open decisions: Git probes

Part of the [decision register](README.md). Design: [`../2026-12-11-deepening-git-probes.md`](../2026-12-11-deepening-git-probes.md).

Status on 2026-12-11: the Operator approved the recommendation on every entry in this file, so each "Recommendation" line is the decision. The defect issues for the entries listed in section 2 of the README are filed. The text below is as written at review time, so a mention of a drafted issue means the issue now named on the entry's Unblocks line.

The design (`docs/design/2026-12-11-deepening-git-probes.md`) adds one leaf module, `src/charlie_work/git_probes.py`, that owns the argv, timeout class, retry eligibility and exit-code reading for the git questions the orchestrator asks about its own repository and worktrees. Each read probe answers yes, no or a third "could not tell" value, and the caller keeps its own policy for that third answer. It lands in 20 pull requests (PRs): steps 1 to 12 change no decision, steps 13 to 19 each change one named reading, and step 20 retires leftovers. Five defects in today's code were reproduced with failing tests and independently confirmed, and each has a drafted issue. 19 decisions follow: 16 from the design's open questions and 3 added. No drafted issue waits on a choice outside them, so there are no D entries.

### GIT-Q1. Reset guard: what a failed commit count does
**Decide:** When the reset guard is checking a branch that is not on origin, `merge-base` succeeds and `rev-list --count` then fails, should the guard raise `WorktreeProbeFailedError` or return the local-commits refusal?

**Today:** The count refuses only when `ok`, a digit string and greater than 0. Any other result falls through to `return None`, which permits the reset (`src/charlie_work/worktree.py:2302-2318`). Every other probe failure in the same function raises `WorktreeProbeFailedError`. Five callers act on the answer: dispatch through `create_worktree`, the two Adapters (`claude_code.py:1220`, `devin_shell.py:364`), `orchestration/misc_worker_dispatch.py:517` (blocker clear) and `worktree_pr_lanes.py:256` (closed-unmerged reclaim). So today the fail-open also lets a blocker clear and a closed-unmerged worktree be reclaimed.

**Options:** (a) raise `WorktreeProbeFailedError`: the dispatch fails as `worktree_probe_failed` and redispatches under the cap, blocker clear keeps the blocker, and reclaim declines as terminal; (b) return the local-commits refusal: immediate judgment Escalation or rescue capture, with a reason that claims commits nobody counted; (c) keep the fail-open: a transient lock can delete the only copy of a Worker's commits.

**Recommendation:** (a) Raise `WorktreeProbeFailedError`, and name all five callers and their fail-closed outcome in the issue. Confidence: high.

**Why:** A failed count is a probe failure, not evidence of commits, and every caller already catches this error and fails closed, so no new unhandled raise appears. The defect is reproduced and no test pins the fail-open. Cost: on the Windows host, lock-induced exit 128s that silently permit the reset today will redispatch, and a persistent one spends the redispatch cap; on the blocker-clear and reclaim paths the cost is a kept blocker or a declined reclaim, not a redispatch.

**Best case against:** Option (b) would let `misc_worker_dispatch` run its salvage-before-clear step, which (a) skips because the probe-failed path keeps the blocker without salvaging.

**Gates:** Step 13, or an inline fix before the migration (GIT-A2).

**If wrong:** a few-line revert to the other refusal kind, low cost.

**Unblocks:** `reset-guard-count-fail-open` (filed as issue 3355).

### GIT-Q2. Reset guard: remote tip missing from the local store
**Decide:** When origin has the branch at a tip this clone has never fetched, should the reset guard keep its judgment Escalation, and raise `WorktreeProbeFailedError` only when both commits are present and ancestry still cannot be answered?

**Today:** `merge-base --is-ancestor <local> <remote>` is read as `.ok`; any failure, including exit 128 for an unknown remote object, returns the "diverged from origin" refusal (`src/charlie_work/worktree.py:2328-2342`). The guard only runs `ls-remote` and never fetches (`worktree.py:2264-2283`). That refusal text claims local commits not on the remote branch, which is false when origin merely gained commits that contain the local tip (for example GitHub's "update branch").

**Options:** (a) keep the Escalation when the remote object is absent, probe-failed only with both objects present, and reword the absent-object refusal to say what is known; (b) the same routing with today's text unchanged; (c) fetch the remote tip inside the guard first: more accurate, but adds a network failure mode to a safety guard; (d) treat every inconclusive answer, including a missing object, as probe-failed: a deterministic condition loops through redispatch until the cap.

**Recommendation:** (a) Keep the judgment Escalation when the remote tip is not in the local store, raise `WorktreeProbeFailedError` only when both objects are present, and in the same step reword the missing-object refusal to "origin/<branch> at <tip> is not in the local object store, so it cannot be confirmed that the local commits are on origin", keeping the substring "local commit". Confidence: medium.

**Why:** A missing remote object is deterministic and would loop under redispatch, and a fetch inside the guard adds a failure mode. The reason string is what you read, and `_worktree_unsafe_kind_from_reason` classifies by the substring "local commit" (`worktree_unsafe_kinds.py:56-59`), so rewording is safe if that substring stays; salvage-before-clear in `misc_worker_dispatch.py:528-531` keys off the same classification and is unaffected. Cost: the "update branch" case still escalates although a reset would be safe, as today.

**Best case against:** Option (b) as drafted keeps a refusal text that asserts diverged local commits nobody confirmed, the same false-reason problem GIT-Q1 avoids; this entry amends the original recommendation to add the rewording.

**Gates:** Step 18, which needs `commit_exists` (step 5) and the worktree binding (step 6).

**If wrong:** fetch-then-decide can be added later at no loss; low.

**Only you know:** how often origin branches gain commits this clone has not fetched (GitHub "update branch", Reviewer pushes); `events.db` counts of `worktree_unsafe_local_commits` with "diverged from origin" in the reason would show it.

**Unblocks:** `reset-guard-ancestry-error-as-diverged` (filed as issue 3356).

### GIT-Q3. Rework attach: refuse on a failed ancestry probe
**Decide:** (a) When the local branch is present and a rework attach ancestry probe fails, should it raise `WorktreeProbeFailedError` instead of moving the branch to origin? (b) Should the origin-only attach stop reporting `reclaimed='reset-origin:different-patch-id'` and get its own value?

**Today:** Both ancestry checks read any failure as "not an ancestor", so a timeout sends an ahead branch down the diverged route: snapshot, then `git branch -f <branch> origin/<branch>`, discarding local commits from the branch (`src/charlie_work/worktree.py:4054-4083`, `_is_ancestor` at `:1324-1331`); this is reproduced. When the local branch is absent the probes legitimately exit 128 and `git branch -f` is how the branch is created, which then reports the false `reset-origin:different-patch-id` (`worktree.py:1679-1711`). `reclaimed` is only carried through (`worker.py:908,938`, `claude_code.py:239,1583`, `dispatch_results.py:68,120`, `devin_shell.py:157,631`); no code branches on a `reset-origin:` value.

**Options:** (a) refuse on a real probe failure after resolving `refs/heads/<branch>` first, and give the origin-only attach its own `reclaimed` value; (b) refuse, but leave the false value; (c) keep moving to origin on any failure: a transient error moves the branch, limited by the snapshot.

**Recommendation:** (a) Resolve the local ref first; keep today's path exactly when it is absent; raise `WorktreeProbeFailedError` when both tips are present and the relation is inconclusive. Give the origin-only attach its own value (for example `fetch-origin:local-absent`) and update the value list at `worktree.py:379` plus the stale comments at `claude_code.py:191`, `dispatch_results.py:45` and `devin_shell.py:118` in the same PR. Confidence: high.

**Why:** A transient git error should not move a branch, and "local branch absent" is the ordinary origin-only state, so it must keep working. The new `reclaimed` value changes reported text only and makes it true. Cost: one more `worktree_probe_failed` source in redispatch counts, and one extra git call ahead of the probes, which may break argv-ordered fakes, so the Worker must run the rework tests before and after.

**Best case against:** The diverged route already snapshots before `git branch -f` (`worktree.py:4058`), so today's cost of a transient error is a moved branch, not lost work; and a new `reclaimed` value spreads comment drift unless every list is updated.

**Gates:** Step 15; part (b) could land alone as a small inline fix.

**If wrong:** (a) is one revertable step and (b) changes a reported string; low.

**Only you know:** whether any script or dashboard outside the repository greps dispatch payloads for `reset-origin:different-patch-id`; nothing in `src/`, `scripts/`, `docs/RUNBOOK.md` or `README.md` does.

**Unblocks:** `rework-attach-ancestry-error-moves-branch` (filed as issue 3347) (its Change covers part (a) only and puts part (b) out of scope).

### GIT-Q4. Recovery: read an undetermined count as "has commits"
**Decide:** In `create_worktree` recovery, should a failed or non-integer commit count read as "has commits" (rework-style attach) instead of "no commits" (prune)?

**Today:** `has_commits = rev_list_result.ok and int(...) > 0` at `src/charlie_work/worktree.py:3713` and `:3777-3779`, while a failed `merge-base` four lines earlier reads as "has commits to be safe". A failed count therefore takes the clean path: reset guard, best-effort attempt snapshot (`_snapshot_before_delete`, a no-op without `issue_number`, `worktree.py:3234-3246`), `git branch -D`, `reclaimed='pruned'`. The `int()` is unguarded. Reproduced: the redispatched Worker starts from base instead of continuing.

**Options:** (a) read an undetermined count as "has commits": the dispatch attaches the existing branch; (b) keep today's reading and rely on the reset guard, which has the GIT-Q1 fail-open on the same command.

**Recommendation:** (a) Read a failed or non-integer count as "has commits" at both recovery sites. Confidence: high.

**Why:** It matches the merge-base reading next to it and removes the unguarded `int()`. The two failures are correlated: when one `rev-list` fails the guard's next one likely fails too, so the guard is a weak backstop. Cost: a recovery that should have started fresh from base occasionally reuses an old branch with a stale base, which costs far less than a pruned branch.

**Best case against:** Prune is not unguarded: the reset guard and an attempt snapshot run before `git branch -D`, and the attach cost is a stale-base reuse, not nothing.

**Gates:** Step 14, or an inline fix before the migration (GIT-A2), which also settles GIT-A1.

**If wrong:** revert one condition; very low.

**Unblocks:** `recovery-failed-count-prunes` (filed as issue 3345).

### GIT-Q5. Salvage push: name for a failed ancestry probe
**Decide:** When salvage push cannot answer the remote-tip ancestry question, should it return a new skip reason classed transient, or reuse `remote_probe_failed`?

**Today:** `_is_ancestor` reads any error as "not an ancestor", so salvage returns `skip_reason='diverged'` (`src/charlie_work/worktree.py:1234-1237`), which `salvage_retry` classes as fall-through, "someone else may be writing the branch" (`salvage_retry.py:81-92`); this is reproduced. `TRANSIENT_SKIPS` is read only during a retry after a timed-out push (`salvage_retry.py:140-150`); the first salvage from the dead-Worker sweep and `misc_worker_dispatch` only records the reason in an event payload. A source-derived test forces every skip reason into exactly one class (`tests/test_salvage_retry.py:601-636`).

**Options:** (a) a new reason named after the failing local step and added to `TRANSIENT_SKIPS`: events say what failed; (b) reuse `remote_probe_failed`: no classification change, but events blame the remote for a local git failure.

**Recommendation:** (a) Add a new transient reason named like the existing `count_failed` and `base_unresolvable` (for example `ancestry_failed`), update the `salvage_retry` module docstring (`salvage_retry.py:20-23`) that lists `diverged` as the moved-remote case, and state in the issue that the retry change applies only to a retry after a push timeout. Confidence: high.

**Why:** Two local-failure reasons are already transient, and the source-derived test makes forgetting to classify a new one fail the suite. A distinct name keeps `events.db` honest. Cost: the gain is smaller than the design claims, since the first salvage attempt still only records a string.

**Best case against:** Outside the retry-after-timeout path the change is only a different string in an event payload; this entry amends the original recommendation to narrow the claimed effect and align the name.

**Gates:** Step 16, independent of other behaviour steps.

**If wrong:** rename later; recorded events keep the old name; low.

**Only you know:** whether any external query or dashboard counts salvage skip reasons by name; nothing in the repository does.

**Unblocks:** `salvage-push-ancestry-error-as-diverged` (filed as issue 3346) (its Change uses the name `ancestry_probe_failed` and skips the docstring update; align before filing).

### GIT-Q6. Local path merge on an inconclusive fast-forward check
**Decide:** Should step 17 change what `merge_branch_into_base` does when its fast-forward check cannot answer, or should the step be dropped?

**Today:** Both ancestry calls read failure as False and take the `--no-ff` route (`src/charlie_work/local_lane.py:413-420`). That route asks git itself (`local_lane.py:470-533`): an already-contained head reports "up to date" and returns ok, a fast-forwardable head gets a merge commit with the tree the suite tested, and a genuinely broken git fails the merge and returns `deferred`. So the worst outcome of a transient probe failure today is one extra merge commit, or `merged` where `already_merged` would be accurate.

**Options:** (a) drop step 17 and keep the `--no-ff` route; (b) hybrid: check both commits exist first, `error` if either is absent, `deferred` if the relation is inconclusive with both present; (c) plain `deferred`: no cap on deferrals; (d) plain `error`: clears the suite pairing and escalates on the first transient git error.

**Recommendation:** (a) Drop step 17. If you want it anyway, use (b) and treat it as optional and low value. Confidence: medium.

**Why:** A probe needs changing when its failure leads to a wrong or destructive action, and here the next action is itself an authoritative git check. Every option that changes it trades a cosmetic extra merge commit for a new no-merge outcome, and `error` adds an Escalation. Cost: an occasional extra merge commit and a slightly inaccurate `merged` status stay.

**Best case against:** The hybrid stops a deterministic cause (a ref whose object is missing) from being read as mergeable; but that case already fails in `git worktree add` or the merge today, so step 17 neither creates nor removes it. This entry flips the original recommendation, which was the hybrid.

**Gates:** Step 17, which needs `tip_relation` (step 15) and `commit_exists` (step 5); dropping it shortens the plan.

**If wrong:** the hybrid can be added later as one step; low.

**Only you know:** whether a linear history on the Local path (no avoidable merge commits, accurate `already_merged`) matters enough to you to justify step 17.

### GIT-Q7. Push argv and read-back failure classification
**Decide:** (a) Keep `git push origin <branch>` or move to an explicit refspec? (b) Should every failed read-back after a successful push count as a transient push failure for salvage retry?

**Today:** `push_branch` runs the push, then a retried `ls-remote` read-back (`src/charlie_work/worktree.py:4572-4634`). The retry decision is re-derived on a later Repo pass from the event ring: `latest_retryable_failure` matches "timed out after" in the persisted error text (`salvage_retry.py:171-191`), written by two emitters (`dead_worker_sweep/decide_pre.py:104`, `salvage_retry.py:267`). So a read-back timeout is transient by accident of wording, while a read-back that exits non-zero is final; the module docstring states "Transient means a timeout and nothing else" (`salvage_retry.py:25-32`).

**Options:** (a) keep the argv and widen transient to every read-back failure, persisted as a structured event field with a text-match fallback; (b) keep the argv and today's set (only timeouts transient); (c) explicit refspec: changes what pre-push hooks in managed repositories see.

**Recommendation:** (a) Keep `git push origin <branch>` byte-identical. In step 19 classify every read-back failure as transient, write the classification as a structured field in both `salvage_push_failed` emitters, have `latest_retryable_failure` read that field and fall back to today's text match for events without it, and rewrite the docstring rule in the same PR. Confidence: high.

**Why:** A failed read-back after a push that exited 0 says nothing was refused, and every retry re-probes first and only fast-forwards (`worktree.py:1214-1236`), so retrying is safe and bounded by `salvage_push_retries`. Because the policy runs on persisted text, a field only on `SalvagePushResult` changes nothing, and dropping the text match without a fallback stops retrying failures already in the 2000-entry ring. Cost: a read-back that fails for a lasting reason spends retry budget before reaching the guards, and a documented rule is reversed.

**Best case against:** As drafted, step 19 carried the status on `SalvagePushResult` only, which is a no-op across Repo passes; this entry amends the step to persist the classification and keep a fallback.

**Gates:** (a) gates nothing and step 11 assumes it; (b) is step 19, after step 11.

**If wrong:** one classification set to revert; low.

### GIT-Q8. Keep per-client git timeouts
**Decide:** Keep each client's git timeout (worktree 60s local and 20s remote, Local path 120s, main-sync and main CI (continuous integration) reclaim 30s) permanently, or unify local probes at 60s later?

**Today:** The values are module constants (`src/charlie_work/worktree.py:103,106`, `local_lane.py:47`, `main_sync_git.py:18`, `main_ci_reclaim.py:86`), and `worktree_archive.py:30` and `worktree_stranded_tip.py:37` redeclare 60 to avoid an import cycle. The design binds each in a `GitExec` and changes none.

**Options:** (a) keep the per-client values; (b) unify local probes at 60s: halves the Local path's tolerance and doubles main-sync's worst-case wait with no defect motivating it.

**Recommendation:** (a) Keep each client's timeout as it is, bound in its `GitExec`, and schedule no unification step. Confidence: high.

**Why:** No defect traces to a timeout value, and each value bounds a different Loop's latency. Step 12's `DEFAULT_EXEC` already removes the redeclared constants without changing a value. Cost: none beyond several visible values.

**Best case against:** Unification would remove the redeclared 60s constants whose drift would go unnoticed; step 12 removes them anyway.

**Gates:** Nothing.

**If wrong:** a one-line change per client; very low.

### GIT-Q9. Retry reach of two remaining git calls
**Decide:** (a) Should the fallback fetch in `remote_branch_ahead_count` go through the retried remote runner? (b) Should the local ancestry check in `salvage_branch_reachable_from_main` move off the 20s network runner to one 60s local attempt?

**Today:** (a) The fetch calls `run_captured` directly at the remote timeout with no retry (`src/charlie_work/worktree.py:1037-1046`), though #1778 made `_run_remote_captured` the chokepoint for every read-only remote call (`worktree.py:128-146`); its failure message also reports the `rev-parse` error, not the fetch error. (b) The ancestry check is local but runs through the network runner and fails open by design (`worktree.py:4727-4736`).

**Options:** (a) yes: a network blip is retried instead of reported as "base not resolvable"; (a) no: leave it un-retried; (b) yes: an honest timeout class, fail-open preserved, worst-case wait grows from about 40s to 60s; (b) no: keep it as is.

**Recommendation:** Do both, each as its own small optional step after step 8; fix the fetch-failure message in (a); decline (b) first if the plan needs trimming. Confidence: medium.

**Why:** (a) is a plain miss against #1778's rule and the fetch is read-only. (b) moves no decision; its only value is an honest timeout class. No fake asserts the timeout on either call. Cost: (a) lengthens a sweep probe's worst case by the retry backoff; (b) adds about 20s to a worst case.

**Best case against:** The design itself left both sites inline because moving them changes a reading or timeout class, so they grow the plan; (b) in particular buys only accuracy.

**Gates:** After steps 6 and 8; independent of all other steps.

**If wrong:** each is a one-line revert; very low.

### GIT-Q10. Vocabulary: "Git probe" and the third answer
**Decide:** Add "Git probe" to `CONTEXT.md`, and which word is canonical for a probe's third answer?

**Today:** `CONTEXT.md` has no entry for probes; it defines Host port (`CONTEXT.md:80-82`), which this design deliberately is not. The code already says "inconclusive" for a git probe that cannot answer (`src/charlie_work/local_lane.py:96`, `local_work_park.py:68,267,381,423`), and the Worker liveness probe uses it with its own deferral cap (`config.py:2118-2122`). The design uses two enums with an `UNKNOWN` member, `Tri.UNKNOWN` and `Relation.UNKNOWN` (design lines 96 and 156), and "could not determine" in prose.

**Options:** (a) add the entry and pick "inconclusive", the existing house word; (b) pick "unknown", matching the design and carrying no policy elsewhere; (c) pick "could not determine", clear in prose and awkward as a name; (d) add no entry.

**Recommendation:** (a) Add "Git probe" (avoid: git port, Host port) with "inconclusive" as the third answer. Before step 5, rename `Tri.UNKNOWN` and `Relation.UNKNOWN` and the section 10 prose. The entry must say the caller owns what an inconclusive answer means and that no shared deferral cap applies. Confidence: medium.

**Why:** Any other word creates a synonym the glossary must then forbid. Renaming costs nothing before step 5 writes code. Cost: readers may assume a Git probe's inconclusive answer is deferred and capped like the liveness probe, which the entry text has to rule out.

**Best case against:** "inconclusive" already carries policy (`max_inconclusive_probe_deferrals`), and "unknown" carries none; this entry amends the original recommendation to cover both enums.

**Gates:** Step 3, and must precede step 5.

**If wrong:** after step 5 a rename touches every client; before it, nothing.

### GIT-Q11. Architecture decision record for typed git probes
**Decide:** Write an architecture decision record (ADR) recording: git questions are typed probes with three-valued answers and no git Host port; a probe never decides what the third answer means; pushes never sit behind retry; the scope stops at `supervise.py` and `ci_fleet_anchor.py`?

**Today:** `docs/adr/` holds 0001 to 0010, with ADR-0006 the analogous transport decision. The push rule lives only in prose (`src/charlie_work/worktree_stranded_tip.py:129-136`), and that prose forbids putting a push behind the transport retry loop (`run_git_with_retry`), not policy-level re-pushes. `salvage_retry.retry_failed_salvage_push` already re-runs `push_branch` after a timed-out push (`salvage_retry.py:287`, called at `worktree.py:3536`), and GIT-Q7 widens that.

**Options:** (a) all four decisions plus the `worktree.run_captured` note and test-injection order; (b) only the first three; (c) no ADR, docstrings only.

**Recommendation:** (a) Write it with all four decisions, the `run_captured` note and the test-injection order, worded so the push rule reads "a push never goes through the transport's read-only retry (`run_git_with_retry` or its successor); a caller may re-attempt a push as bounded policy that re-probes the remote first, as `salvage_retry` does". Number it at merge time (GIT-A3). Confidence: high.

**Why:** Each decision is easy to undo by a well-meaning later change, and the rejection of a git Host port needs a durable home. The narrowed push wording stops the ADR from contradicting the salvage retry it should protect. Cost: one docs-only PR that needs your acceptance before step 5.

**Best case against:** The literal rule "pushes never sit behind retry" makes existing salvage retry look like a violation; this entry amends the original recommendation to narrow that wording.

**Gates:** Step 3; step 5 waits on acceptance; steps 1, 2 and 4 can proceed.

**If wrong:** a later ADR supersedes it; low.

### GIT-Q12. Three-valued has-origin probe
**Decide:** Add a three-valued has-origin probe as a follow-up, and does any has-origin caller need a fix now?

**Today:** `worktree._has_origin_remote` and `main_sync_git.has_origin` run `git remote get-url origin` and read `.ok`, so a timeout reads as "no origin" (`src/charlie_work/worktree.py:925-937`, `main_sync_git.py:57-58`). Most callers then misroute without losing work. One does more: `_resolve_default_branch_ref` returns `HEAD` when there is "no origin" (`worktree.py:873-875`), and its docstring says that fallback is how operator commits leaked into Worker PRs in #239. A false "no origin" also skips pushing the salvage ref (`worktree.py:2546-2556`) and archives then permits a reset (`worktree.py:3464`).

**Options:** (a) a follow-up round after step 20, yes on exit 0, no on exit 2, inconclusive otherwise, callers keep their policy; (b) do it inside this plan: widens the client list; (c) never.

**Recommendation:** (a) Schedule the general probe as a follow-up after step 20 at normal priority, and file the `_resolve_default_branch_ref` site now as its own small issue: an inconclusive `get-url` there raises, which the Adapters already turn into a failed dispatch, and never returns `HEAD`. Confidence: medium.

**Why:** One failed local git call can base a fresh Worker branch on the operator checkout's `HEAD` and ship unpublished commits in a Worker PR, the #239 outcome, and the fix fits that function's documented `RuntimeError` contract. The remaining misrouting loses no work and can wait. Cost: one more small issue now; no issue is drafted for it yet.

**Best case against:** The original recommendation was a low-priority follow-up only, missing the `HEAD` fallback; this entry amends it to raise priority and split that site out.

**Gates:** Nothing in this plan.

**If wrong:** the follow-up can be pulled forward; low.

**Only you know:** whether `events.db` shows main-sync `no_origin` skips or archive parks on repositories that do have origin; that would raise the follow-up's priority further.

### GIT-Q13. Flat public wrappers and the orphan redispatch cap
**Decide:** Do `remote_branch_head_sha`, `remote_branch_ahead_count`, `push_branch` and `branch_head_sha` stay as flat, policy-carrying names, or is a later round planned to move their callers onto three-valued answers?

**Today:** The first two are re-exported (`src/charlie_work/workflow.py:125-126`) and resolved by name at call time through `dead_worker_sweep/ports.py:23-24,51-52`; tests reference the four in 16, 10, 26 and 15 files. One caller misreads the flat value: `remote_branch_head_sha` returns `None` for both "absent" and "probe failed" (`worktree.py:966-982`), the sweep fingerprints that as `none:<local>` (`dead_worker_sweep/decide_common.py:125-126`), and `decide_redispatch.py:38-50` reads a changed fingerprint as head progress. So one failed `ls-remote` between two passes resets the orphan redispatch history, and a flaky remote can keep the #1243 cap from tripping (by reading, not run).

**Options:** (a) keep the names; migrate an individual caller only on a concrete defect; (b) plan a later round: touches the by-name ports table and about 67 test files.

**Recommendation:** (a) Keep the four names with no scheduled migration and record that in the ADR, and file the orphan redispatch cap as its own defect: a failed remote head probe must not count as head progress (migrate that caller, or have the sweep carry a probe-failed marker). Confidence: medium.

**Why:** A blanket migration is poor value given the by-name ports and the test patch surface, and caller-by-caller migration needs a concrete first caller, which this is. Cost: two styles at those call sites, and one more issue, not yet drafted.

**Best case against:** The original claim that no caller misreads the flat value is false; this entry amends it to add the redispatch-cap defect.

**Gates:** Nothing.

**If wrong:** caller-by-caller migration stays available; low.

### GIT-Q14. Shrink-only guard on inline probe argv
**Decide:** Add a shrink-only AST (abstract syntax tree) count of the four probe argv shapes outside `git_probes.py`, and where?

**Today:** The repository already uses per-file shrink-only ratchets (`tests/test_harness_name_branch_ratchet.py`, `tests/test_github_transport_legacy_argv.py`). The design puts the guard in step 20, beside the characterization retirement and its collect-gate exemption, excluding `supervise.py`, `ci_fleet_anchor.py`, `janitor.py` and `foreman/tree.py`.

**Options:** (a) add it as its own PR after step 12; (b) add it inside step 20: a larger last step mixed with an exemption; (c) skip it: new inline probes reappear unnoticed.

**Recommendation:** (a) Add the guard as its own PR after step 12, separate from step 20. Confidence: high.

**Why:** Without it the migration erodes one inline probe at a time, which is how the 228 sites arose. Steps 13 to 19 only lower counts, so a shrink-only baseline costs them nothing. Cost: one more baseline to maintain.

**Best case against:** An argv-shape count is easy to evade with a helper or constant and says nothing about new probe shapes.

**Gates:** After step 12; independent of steps 13 to 19.

**If wrong:** delete the test; very low.

### GIT-Q15. Collect-gate exemption for characterization tests
**Decide:** Approve the operator-applied `collect-gate-exempt` label per step when characterization tests are retired, or require every leaf to be relocated by name?

**Today:** The collect-only gate fails a PR that removes a test leaf name unless it reappears verbatim in a sibling module (`tests/test_collect_only_gate.py:9-18`); a rename counts as a removal, and the exemption is a human-applied label (`docs/RUNBOOK.md:82,249-264`). Steps 13 to 19 each flip a characterization row; step 20 folds or deletes the rest.

**Options:** (a) name leaves by site and fault so behaviour steps flip assertions without renaming, relocate in every step, and exempt once in step 20; (b) exempt per step: up to eight manual label actions; (c) never exempt: retired rows live forever.

**Recommendation:** (a) Name characterization leaves (and parametrize ids) by site and fault, never by outcome; require relocation by name in every step; prefer relocating to deleting in step 20; approve the label once for step 20, covering only the leaves it truly deletes, listed in the PR body. Confidence: high.

**Why:** A leaf named after today's outcome must be renamed when a behaviour step flips it, which the gate treats as a removal. Neutral names avoid that. Cost: one manual label action, possibly none.

**Best case against:** Verbatim relocation into the site test files may remove the need for any exemption.

**Gates:** Must be settled before step 1 is written.

**If wrong:** extra exemptions later; low.

### GIT-Q16. Sequencing against two other worktree.py candidates
**Decide:** This work, the `create_worktree` restructuring and the writer-verdict candidate edit the same blocks of `worktree.py`. Which lands first?

**Today:** `src/charlie_work/worktree.py` is 5785 lines against a ratchet mark of 5800, but the baseline file records a reviewed hand-raise to the next `MARK_QUANTUM` multiple (PR #2197), so line count does not block either candidate. Neither the restructuring nor the writer-verdict candidate has a design doc in `docs/design/`.

**Options:** (a) the GIT-A2 inline fixes, then git probes steps 1 to 7, then the others, behaviour steps interleaving freely; (b) the restructuring first: probes then migrate into moved code; (c) concurrent: guaranteed conflicts in the reset guard and recovery blocks.

**Recommendation:** (a) Land the GIT-A2 inline fixes, then git probes steps 1 to 7, before the other two start, justified by conflict avoidance, not headroom; pause after step 7 if either candidate is more urgent. Confidence: medium.

**Why:** The probe steps are small and argv-neutral, so the later restructuring moves named probes instead of raw argv blocks. Cost: the other two candidates wait about eight PRs.

**Best case against:** The ratchet does not force this order, and relative urgency is a priority question the code cannot settle; this entry amends the original recommendation (which ran to step 12 and cited headroom).

**Gates:** The start of the other two candidates, nothing in this plan.

**If wrong:** pause after step 7; low.

**Only you know:** whether either the `create_worktree` restructuring or the writer-verdict candidate is already queued or more urgent.

### GIT-A1. Step 7's non-integer count reading
**Decide:** Step 7 is labelled neutral but turns a non-integer count at the two recovery sites from a `ValueError` into "no commits", which heads for prune. Accept that, or change step 7?

**Today:** At `src/charlie_work/worktree.py:3713` and `:3777-3779` an `ok` result with non-integer output raises `ValueError`, caught at `claude_code.py:1219`, which fails the dispatch. Step 7 would read it as `has_commits=False`, the unsafe direction.

**Options:** (a) accept as written: a fail-open change inside a neutral step; (b) step 7 maps a non-integer count to "has commits" and says so; (c) land GIT-Q4 inline first, so step 7 reproduces the fixed reading.

**Recommendation:** (c) Land the GIT-Q4 reading inline before the migration; if that is declined, (b). Confidence: high.

**Why:** A step labelled neutral must not move even an unlikely failure toward deletion, and the fix costs nothing. Cost: negligible either way.

**Best case against:** The case is close to unreachable, since `rev-list --count` prints digits on success.

**Gates:** Step 7.

**If wrong:** negligible.

### GIT-A2. Fix the confirmed defects inline before the migration
**Decide:** File and fix the reset guard fail-open (GIT-Q1) and the recovery count reading (GIT-Q4) now as small independent issues, before and regardless of the 20-step migration?

**Today:** The design admits each defect could be fixed in place in a few lines, and that if steps 13 to 19 are never scheduled the fail-open readings remain. The reset guard fail-open is reproduced and reaches blocker clearing and closed-unmerged reclaim as well as dispatch; no test pins it. Two further defects surfaced in GIT-Q12 (`HEAD` base fallback, `worktree.py:873`) and GIT-Q13 (orphan redispatch cap, `decide_redispatch.py:38-50`).

**Options:** (a) fix inline first, one Worker PR each with a real-repository regression test, and the migration later pins the fixed behaviour; (b) wait for steps 13 and 14: the fail-open stays live for at least 12 PRs, or forever if the migration stalls.

**Recommendation:** (a) Fix GIT-Q1 and GIT-Q4 inline now as two issues, and also file the GIT-Q12 and GIT-Q13 defects as independent issues; the migration then drops steps 13 and 14 and step 1 pins the fixed readings. Confidence: high.

**Why:** A reproduced fail-open in a guard that protects unpushed commits should not wait on a refactor that is not accepted. Inline fixes have the smallest blast radius. Cost: steps 1, 7, 13 and 14 of the plan need editing, and about 4 of the 15 lines of `worktree.py` headroom are used (a reviewed hand-raise exists if needed).

**Best case against:** Fixing inline means editing an unaccepted plan and spending headroom before step 4 frees more.

**Gates:** Precedes step 1; waits on no other decision except GIT-Q1 and GIT-Q4 for the fix's shape.

**If wrong:** each fix is a revertable few-line change; low.

**Unblocks:** issue drafts `reset-guard-count-fail-open` (filed as issue 3355), `recovery-failed-count-prunes` (filed as issue 3345).

### GIT-A3. Assigning the ADR number
**Decide:** Three proposals (git probes, reconcile-readonly and reviewer-claim) each claim ADR-0011. How is the number assigned?

**Today:** `docs/adr/` ends at 0010. `docs/design/2026-12-11-deepening-reconcile-readonly.md:300` and `docs/design/2026-12-11-deepening-reviewer-claim.md:296,309,335` also claim 0011, and the git-probes step 3 hard-codes the file name.

**Options:** (a) assign the next free number at merge time, referring to the ADR by exact title until then; (b) reserve numbers now in survey rank order.

**Recommendation:** (a) Assign the next free number at merge; edit step 3 to say "next free ADR number". Confidence: high.

**Why:** Whichever ADR merges second would otherwise collide on file name and references. Cost: a grep for the number finds nothing until merge.

**Best case against:** Title references drift if the title is edited during review.

**Gates:** Step 3.

**If wrong:** a renumbering PR; low.
