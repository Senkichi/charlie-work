# Open decisions: Fleet registry and Lane

Part of the [decision register](README.md). Design: [`../2026-12-11-deepening-fleet-registry-lane.md`](../2026-12-11-deepening-fleet-registry-lane.md).

Status on 2026-12-11: the Operator approved the recommendation on every entry in this file, so each "Recommendation" line is the decision. The defect issues for the entries listed in section 2 of the README are filed. The text below is as written at review time, so a mention of a drafted issue means the issue now named on the entry's Unblocks line.

The design (`docs/design/2026-12-11-deepening-fleet-registry-lane.md`, status Proposed) replaces the raw `fleet.json` dict reads with one typed Fleet registry of Registered repos, and adds a Lane opener that builds each Lane of a Fleet pass, in a 15-step migration. Along the way it fixes several confirmed defects where a damaged registry entry falls back to the process current working directory (cwd) or crashes fleet-wide commands. Fifteen decisions follow: the doc's twelve open questions (FRL-Q1 to FRL-Q12) and three added ones (FRL-A1 to FRL-A3). Every drafted issue's open choice is already one of these, so there are no D entries. PR means pull request; ADR means architecture decision record.

### FRL-Q1. Rootless registry entry becomes a stale entry
**Decide:** Whether a `fleet.json` entry with an absent, null or blank `repo_root` stops meaning the cwd and becomes a stale entry everywhere (reported, skipped, and pruned after `grace_days`), or is only skipped and reported and never pruned.

**Today:** Eight sites build `Path(entry.get("repo_root") or "")` (`src/charlie_work/fleet_dispatch.py:2185`, also 463, 529, 674, 917, 2623; `fleet_lanes.py:257`; `fleet_status.py:126`), and `Path("")` is `.`, whose `is_dir()` is True; the comment at `fleet_dispatch.py:2182-2184` wrongly assumes `is_dir()` rejects it. `scripts/fleet-pass.ps1:15-24` starts the fleet process in the charlie-work checkout, so a rootless entry runs a real Lane on charlie-work under another repo's key (reproduced). The queue commands crash with TypeError instead (`cli.py:1462`, `1501`), `scripts/heartbeat_check.py:648-657` also crashes on a null root and uses the cwd for a blank one, and `config_retirement_sweep.py:170-179` already reports a rootless entry as blocked rather than skipping it.

**Options:** (a) Stale and prunable everywhere (step 5); the wrong-repo Lane and the crashes stop, and a dated rootless entry is deleted after `grace_days`; (b) stale and skipped but never pruned; same fix, but the dead entry is reported every pass forever; (c) leave it; the cwd Lane and the queue crash remain.

**Recommendation:** (a) Approve step 5, tighten `tests/test_fleet_dispatch_api_worker.py:370-395` and `tests/test_fleet_dispatch_helpers.py:587` in place to assert the skip, add `heartbeat_check.load_repos` to the fix (or a sibling issue), and keep `config_retirement_sweep` reporting rootless as blocked. Confidence: high.

**Why:** The cwd fallback was never a chosen policy, and running another repo's Lane on the charlie-work checkout is the worst outcome a registry typo can cause. Stale reuses the existing #1372 path, does not change `fleet status` exit codes (`fleet_status.py:111-117`), and undated entries are never pruned (`fleet_dispatch.py:1751-1755`). The cost: a rootless entry with an old `last_seen` is deleted, and it held no root to lose.

**Best case against:** Step 5's site list misses the heartbeat script's raw reader, and flattening every consumer to "skip" would break the sweep's fail-closed "blocked" handling; the recommendation was amended to cover both.

**Gates:** Step 5; needs the step-1 pins only, not the typed registry (step 4).

**If wrong:** A repo that relied on "rootless means here" stops running until any non-dry-run `charlie` command re-registers it through `touch_repo` (`cli.py:890`); fully reversible.

**Only you know:** Whether the live `fleet.json` has any entry with an absent, null or blank `repo_root`, and its `last_seen`; if so, its events and state may already sit in the charlie-work checkout's `.var` directory.

**Unblocks:** `rootless-entry-runs-lane-on-cwd` (filed as issue 3348), `queue-commands-typeerror-null-root` (filed as issue 3338).

### FRL-Q2. Blank state_dir in the live-count walker
**Decide:** When a registry entry's `state_dir` is absent, null or blank, whether `_iter_registered_repo_contexts` skips and reports the repo (step 6 as written) or derives the state dir from `repo_root` and the repo's config.

**Today:** `fleet_registry.py:379` turns a blank `state_dir` into `Path("")`, the cwd, which exists, so the repo is yielded with state dir `.`. The walker feeds the Worker cap (`fleet_live_counts.py:51-80`), the Reviewer cap (`fleet_registry.py:491-516`) and main-sync (`main_sync.py:325-345`), which then writes WriteGate events to an `events.db` in the cwd (`instrumentation.py:331-333`). The cap count usually still skips the repo at the later sessions-dir check, so a wrong count needs an explicit `devin.sessions_dir` or `review_dispatch.reviews_dir`; the Lane itself ignores the recorded value and derives it (`fleet_dispatch.py:2245`).

**Options:** (a) Skip and report; the cwd trap goes away, but a repo with an explicit sessions dir stops counting toward fleet caps (fails open) and main-sync stops syncing it; (b) derive with `runtime_paths(repo_root, repo_config.runtime.state_dir)` and skip only if that directory is missing; counts stay and main-sync writes to the right place; (c) leave it.

**Recommendation:** (b) Derive the state dir only when the recorded value is blank or null, keep skip-and-report when the derived directory is missing, name main-sync in step 6's behaviour statement and pins, and keep `tests/test_issue_3141_fleet_census_lock_free.py` and the null-state_dir test in `tests/test_fleet_registry.py` green. Confidence: medium.

**Why:** Skipping a repo in a cap count is the fail-open direction: its live Workers stop reserving budget. Deriving fails closed, reproduces what `touch_repo` would have written (`fleet_registry.py:258`), and matches the Lane. The cost is moving the config load ahead of the state-dir check for hand-edited entries only, under the fleet launch lock.

**Best case against:** Skip-and-report is what the sibling `registered_state_dirs` already does for a blank `state_dir` (`fleet_registry.py:536-541`), and deriving adds a config load under the launch lock; the recommendation stands because that load only runs for damaged entries.

**Gates:** Step 6; independent of steps 4 and 5.

**If wrong:** A hand-edited blank entry is counted from its configured state dir instead of skipped; a one-line revert with no on-disk change.

**Only you know:** Whether any live `fleet.json` entry has a blank or null `state_dir`, and whether an `events.db` or `state.json` has appeared at the root of the charlie-work checkout the fleet process runs in.

**Unblocks:** `live-count-blank-state-dir-is-cwd` (filed as issue 3349) (its Change implements option (a) and must be rewritten to (b) if this recommendation is taken).

### FRL-Q3. One meaning for a relative config_path
**Decide:** Whether a relative `config_path` in `fleet.json` is resolved against the entry's `repo_root` for the registry readers the typed registry serves (read path only), instead of against the cwd as the config loaders do today, and where the anchoring lives.

**Today:** Retirement anchors a relative path at `repo_root` (`repo_retirement.py:60-62`, used at 112-131 and 270-278), but the loaders pass it as given (`fleet_dispatch.py:2229-2234`, `fleet_registry.py:396-401`, `global_config.py:50`), and a missing file silently yields dataclass defaults; reproduced: `entry_is_retired` says retired while the walker counts the repo. `touch_repo` always writes an absolute path (`fleet_registry.py:256-259`), so only hand-edited or old entries are affected. `scripts/heartbeat_check.py:653-654` and `foreman/collect.py:123-125` also resolve against the cwd and sit outside the typed registry.

**Options:** (a) Anchor at `repo_root` where registry entries are read (in `RegisteredRepo` at step 14, or a shared helper on today's raw sites); loader and retirement agree and the CLI `--config` keeps cwd meaning; (b) anchor inside `find_config_path` or `config_layer_paths`; one place, but breaks a relative `charlie --config` (`cli.py:868`, `928`); (c) reject a relative `config_path` as a config error and skip the repo; strict, but a supported shape stops working; (d) leave the two meanings.

**Recommendation:** (a) Anchor at `repo_root` with the `repo_retirement._config_path` rule, make `config_retirement_sweep` use the anchored path, land it before or inside step 8 (see FRL-Q4), and list the heartbeat script and foreman reader as known cwd-relative readers with their own follow-ups. Confidence: high.

**Why:** Two meanings for one recorded field is a defect: a Lane can run on defaults while retirement reads the real file. Anchoring at the loader would break the single-repo CLI, where a relative `--config` correctly means the cwd. The cost: test fixtures with relative paths (for example `tests/test_fleet_dispatch_loop.py:79`) may start reading a real file under tmp, so the full suite must run.

**Best case against:** "Every registry reader" overstates the reach, since the heartbeat script and foreman keep cwd semantics, and landing step 8 first would import this defect into the read-only commands; the recommendation was amended to scope the claim and fix the ordering.

**Gates:** Step 14, and must precede or join step 8.

**If wrong:** A hand-edited entry that meant a cwd-relative path loads a different file; read-only, so a revert restores the old reading with nothing to migrate.

**Only you know:** Whether the live `fleet.json` has any non-absolute `config_path`, and whether the host's charlie-work checkout has its own `orchestrator.config.yaml` (gitignored, `.gitignore:14`); if so, pull the fix forward on the raw sites.

**Unblocks:** `relative-config-path-two-meanings` (filed as issue 3350).

### FRL-Q4. Read-only fleet commands honour config_path and fleet dir
**Decide:** Whether `charlie fleet status`, `fleet review-queue` and `fleet operator-queue` load each repo's config from the entry's recorded `config_path` and pass `fleet_dir_override` into `OrchestratorApp` (step 8).

**Today:** All three call `load_layered_config(repo_root, None, fleet_dir_override=...)` and build the app without `fleet_dir_override` (`fleet_status.py:83-86`, `cli.py:1466-1469`, `1505-1508`). Under `--fleet-dir X` they read X's registry for the repo list but the default fleet's registry inside each app (`dispatch_state.py:441-442`, `1064-1065`; `misc_queue_and_backlog.py:63-64`). Because they pass None, they read `repo_root/orchestrator.config.yaml` and are immune to the relative-path cwd trap today.

**Options:** (a) Step 8 as written; correct output under `--fleet-dir` and for hand-edited paths, but a relative path resolves against the cwd unless anchored; (b) step 8 with an anchored `config_path` (step 14 first, or its rule inlined); same benefit without importing the FRL-Q3 defect; (c) no change.

**Recommendation:** (b) Approve step 8, separate from step 7, on condition that the config path passed is anchored; passing `fleet_dir_override` into the app needs no condition. Confidence: high.

**Why:** The change only matters where today's output is wrong, and no test pins the None argument (`tests/test_fleet_dir_flag_registry.py` patches the loader). No script reads the affected fields (`scripts/heartbeat_check.py:713-731`). The cost is one pin test, three call-site edits, and an ordering constraint against step 14.

**Best case against:** Step 8 without anchoring makes `fleet status` resolve a relative recorded path against the cwd, a regression in commands that are correct today; the recommendation was amended to add the anchoring condition.

**Gates:** Step 8; needs step 7 and the FRL-Q3 anchoring.

**If wrong:** Under a non-default `--fleet-dir`, cross-repo mention and scope reports name that fleet's repos; reverting drops two arguments.

### FRL-Q5. Non-mapping repos field is an empty registry
**Decide:** When `fleet.json` parses but its `repos` value is not a JSON (JavaScript Object Notation) object, whether every reader sees zero repos and every writer starts the file fresh, as for corrupt JSON (step 3), and what status the typed reader reports.

**Today:** `_load_registry` (`fleet_registry.py:79-97`) empties a missing, corrupt or non-object file but passes a non-object `repos` through, so `_select_repos` (`fleet_registry.py:123`), `touch_repo` (`fleet_registry.py:249`), `fleet status` and the queue commands raise AttributeError (reproduced). `fleet_loop`'s `_select_repos` call (`fleet_dispatch.py:1886`) is outside per-Lane containment, so the `fleet supervise` process aborts at `fleet_dispatch.py:3735`, and every non-dry-run single-repo command fails via `cli.py:890`. `scripts/heartbeat_check.py:636-641` also crashes, the dashboard (`dashboard/sources.py:121-122`) already reports it as corrupt, and the merge hook lets merges through (FRL-A3).

**Options:** (a) Zero repos, typed status EMPTY; crashes stop, but fail-closed callers cannot tell a damaged file from an empty fleet; (b) zero repos for the old loader, typed status UNREADABLE with detail "repos is not a mapping", writers start fresh with a warning; crashes stop and the distinction survives; (c) writers refuse to overwrite and log loudly; the original bytes survive, but every registering command stays broken until a hand fix; (d) leave it.

**Recommendation:** (b) Approve step 3 with a warning naming the discarded shape, report UNREADABLE in `parse_registry` at step 4, add a sibling fix so `heartbeat_check.load_repos` returns its existing error shape (the "fleet-registry" anomaly path at 2666-2669) instead of crashing, and leave the merge hook to FRL-A3. Confidence: high.

**Why:** A non-object `repos` is a damaged file, and the design's own reason for a load status is that empty and unreadable must differ. Zero repos for the old loader matches the corrupt-JSON branch, and the baseline reconciliation still gets None and disables membership cleanup (`fleet_dispatch.py:2472-2481`). The cost: the first `touch_repo` after the damage rewrites the file, losing the unusable original.

**Best case against:** Step 3 changes only `_load_registry`, so the heartbeat script, which parses `fleet.json` itself, keeps crashing with a traceback instead of reporting an anomaly; the recommendation was amended to add that sibling fix.

**Gates:** Step 3, and the status matrix in step 4.

**If wrong:** A reader that needs to tell this shape from corrupt JSON reads the UNREADABLE detail; only the writer overwrite is lossy, as it already is for corrupt JSON.

**Unblocks:** `non-mapping-repos-crashes-readers` (filed as issue 3344) (the writer choice between (b) and (c) is its open question).

### FRL-Q6. Glossary terms and whether Lane covers the reap sweep
**Decide:** Which new terms go into `CONTEXT.md`, and whether Lane is widened to cover the reap sweep or the reap sweep keeps its own term (and loses `LaneMode.REAP`).

**Today:** `CONTEXT.md:175-177` defines Lane as one repo's share of a Fleet pass. The reap sweep runs on its own daemon thread, takes no lock and has no drain or `ignore_pause` (`fleet_lanes.py:224-236`), and the budget rows already record `pass_kind="lane"` versus `pass_kind="reap"` in the fleet `events.db` (`fleet_lanes.py:214`, `287`). The design's `LaneMode.REAP` returns a `Lane` for the reap sweep, with `LanePolicy` flags that mean nothing there.

**Options:** (a) Widen Lane; one handle type, but the glossary disagrees with recorded `pass_kind` data; (b) keep Lane narrow, add Reap sweep, drop `LaneMode.REAP`; terms match data, but about 15 lines of construction stay duplicated in the sweep; (c) keep REAP mode returning a differently named handle; one construction path and a consistent glossary, at the cost of another type and term.

**Recommendation:** (b) Accept Fleet registry, Registered repo, Stale entry, Reap sweep, Lane opener, and Retired repo (with wind-down defined inside it, replacing the compound "Retired and wind-down"); keep Lane unchanged and drop `LaneMode.REAP`. If a shared construction path is wanted later, use (c). Confidence: medium.

**Why:** `pass_kind` values are on disk and must stay stable, and a REAP-mode `Lane` would break the rule that code uses canonical terms. Dropping REAP removes meaningless policy combinations and the `fleet_lanes` late binding (17 test patch sites). The cost: the goal of one opener for both is only half met, and step 11 changes shape.

**Best case against:** Dropping REAP keeps two copies of the construction stack (`fleet_lanes.py:262-281` and `fleet_dispatch.py`), which the design meant to merge; option (c) would keep one path without abusing the term.

**Gates:** Registry terms land with step 4, Lane opener with step 11; the REAP choice sets step 11's shape and the second late binding.

**If wrong:** Adding a REAP mode later is additive; the cost is one duplicated block, foldable later.

### FRL-Q7. Collect-only gate exemption for deletion PRs
**Decide:** Whether you will apply the `collect-gate-exempt` label to the separate PRs that delete tests during this migration, and on what conditions.

**Today:** The Collect-only gate fails a PR when a test leaf name disappears or is renamed and passes additions (`collect_only_gate.py:85-103`); a name removed from one module passes if it reappears in a sibling module (`collect_only_gate.py:67-70`). Only you can apply the exemption, because Workers have no GitHub token (`docs/RUNBOOK.md:249-284`), and the label is head-agnostic, staying across pushes. Deletions arise mainly in step 13 and the step-12 test conversions.

**Options:** (a) Yes, only for deletion-only PRs that list each removed leaf name and successor; few labelled PRs, each reviewable; (b) yes, generally for the migration; simpler, but a lost test hides among planned ones; (c) no; every successor must keep the old name, which some private helpers cannot.

**Recommendation:** (a) Apply the label only to deletion-only PRs listing each removed leaf name and its successor; require pin flips and retargeted or moved `_select_repos` tests to keep their names; remove the label once the PR merges, and re-check the gate's printed waived findings on every head. Confidence: high.

**Why:** The gate exists because test loss is where pinned incident behaviour disappears, the doc's own strongest risk. Keeping names wherever a successor exists means most PRs pass with no action from you. The cost is your attention on perhaps two or three PRs.

**Best case against:** The sibling-module clause already lets moved tests keep their names without the label, and a head-agnostic label lets a later push drop more tests unnoticed, hence the per-head re-check.

**Gates:** The deletion PRs after step 12 and in step 13.

**If wrong:** If withheld, step 13 stalls and the transitional names stay; harmless but the seam stays open (FRL-Q8).

**Only you know:** Whether you are willing to apply the label, and to which PRs.

### FRL-Q8. Transitional late binding and ownership of step 13
**Decide:** Whether the transitional late binding (`late_bound_ports(module)` and the `load=` argument on `RegisteredRepo.load_config`, which keep string patches on `charlie_work.fleet_dispatch.<name>` working) is acceptable, and who owns step 13, which removes it.

**Today:** Call-time late binding has a precedent at `merge_path/ports.py:52-59`, and the doc itself cites a seam of this kind that never closed (`acquire=` at `worker_launch_gate.py:197`). The design makes a missing name a hard AttributeError. There are 347 string patches of the six lane names on `charlie_work.fleet_dispatch` across 31 test files; step 13 keeps `GitHub`, `runtime_paths`, `load_layered_config` and `try_acquire_supervisor_lock` in `fleet_dispatch` for the prologues.

**Options:** (a) Accept, file step 13 as an issue when step 12 merges, and add a ratchet; leftover work stays visible; (b) accept without tracking; risks repeating the `acquire=` outcome; (c) reject and convert every test file in the opener PR; one huge PR against the one-Worker-one-PR rule.

**Recommendation:** (a) Accept, strict on missing names; the step-12 owner also owns step 13, filed when step 12 merges; ratchet on `late_bound_ports(` call sites in `src/` plus a frozen allowlist of the section-8 test files that may still patch lane names (a file may leave, never join). With FRL-Q6 (b), only the `fleet_dispatch` binding is needed. Confidence: medium.

**Why:** The strangler keeps every incident regression test running unchanged until its own file converts. The known failure is a seam outliving its purpose, and an allowlist that only shrinks measures exactly what step 13 removes. The cost is one small test and one issue.

**Best case against:** A raw count of patch strings cannot tell a legitimate new prologue patch of `load_layered_config` from a lane patch, so it would block valid tests; the recommendation was amended from a count to a per-file allowlist.

**Gates:** Steps 11 to 13.

**If wrong:** If step 13 never lands, the code keeps a call-time `getattr` layer and about 350 string patches: working, but the status quo plus one layer.

**Only you know:** Who owns step 13, and whether you want it filed now or when step 12 merges.

### FRL-Q9. Keep retirement derivations separate with a parity test
**Decide:** Whether the separate ways of deciding whether a repo is retired become one function or stay separate under a parity test.

**Today:** There are four derivations. `entry_is_retired` and `touched_retired_flag` read the raw repo-layer YAML (YAML Ain't Markup Language) and keep the recorded flag if it is unreadable (`repo_retirement.py:112-131`, `270-278`); `config_is_retired` reads a loaded config (`repo_retirement.py:257-260`), and the walker reads `repo_config.fleet.retired` directly (`fleet_registry.py:417`); `scripts/heartbeat_check.py:624-627` uses `fleet.get("retired") is True`, resolves the path against the cwd and treats an unreadable file as not retired. The global layer's `fleet.retired` is discarded (`global_config.py:345-350`).

**Options:** (a) Leave them and add a parity test over a table of configs; (b) unify the in-package ones now; more churn in incident-heavy #2754 code for a difference FRL-Q3 already removes.

**Recommendation:** (a) Leave them separate, add the parity test in the step-14 PR, and include the heartbeat's `_repo_retired` in the table or record it as a known divergence with its own follow-up issue. Confidence: high.

**Why:** The raw derivation exists so every pass avoids full validation and deprecation events (`repo_retirement.py:66-79`). After anchoring, the in-package paths differ only on an unreadable file, where the loaded path gives no answer anyway. The cost is keeping small functions in step by a test.

**Best case against:** The heartbeat script is a fourth derivation with different truthiness and unreadable-file handling, and it decides which repos are active (`heartbeat_check.py:2685`); a parity test that leaves it out misses the copy most likely to drift. The recommendation was amended to include it.

**Gates:** Nothing; the parity test rides with step 14.

**If wrong:** The parity test catches drift, and unifying later stays possible.

### FRL-Q10. Sequencing against Mikado and the ADR for the opener
**Decide:** How this migration is ordered against the OrchestratorApp Mikado program and the scheduler candidate, and whether an ADR records the Lane opener's lock-lifetime rule.

**Today:** Steps 1 to 9, 14 and 15 do not touch `OrchestratorApp` construction; steps 10 to 13 rewrite the per-repo block at `fleet_dispatch.py:2181-2323`. Since 2026-11-01 `fleet_dispatch.py` has three commits (3be8be6, 96ab52b, 6cc70d6) and `workflow.py` two (66ac7dd, 6cc70d6); the Mikado plan is marked design only. The lock rule lives only in the no-`cancel_futures` comment at `fleet_dispatch.py:2338-2341`, the newest ADR is 0010, and four designs from the same survey propose 0011.

**Options:** (a) Run steps 1 to 9 now, hold 10 to 13 until no open PR touches that block, do not wait for the scheduler, write an ADR with step 12; (b) wait for Mikado to finish; safe but delays fixes that cannot conflict; (c) run everything now with no ADR; the lock rule stays in a comment a future scheduler may not see.

**Recommendation:** (a) Start steps 1 to 9 and the fix track now; when steps 10 to 13 are picked up, check that no open PR touches `OrchestratorApp` construction or the per-repo block; write the ADR in the step-12 PR, numbered at merge time with the next free number, not a reserved 0011. Confidence: medium.

**Why:** The conflict surface is only steps 10 to 13. Once the Lane owns the lock, the no-`cancel_futures` rule is load-bearing for lock release, and a scheduler rewrite is exactly where it would break, so it needs an ADR. The cost is one ADR and a pre-flight check by the Worker.

**Best case against:** The churn evidence originally understated `fleet_dispatch.py` activity and claimed 0011 for this design while three others also propose it; the recommendation was amended to number the ADR at merge time.

**Gates:** The start of step 10; the ADR gates the merge of step 12.

**If wrong:** A Mikado change landing mid-way forces a rebase of step 12, and the step-1 and step-2 pins catch behaviour drift.

**Only you know:** Whether any Mikado leaf or scheduler work is in flight or planned outside the repo that touches `OrchestratorApp` construction or `fleet_loop`'s per-repo block.

### FRL-Q11. Release the lane lock on BaseException
**Decide:** If opening a Lane fails after the per-repo lock is taken, whether the opener releases the lock on any `BaseException` and re-raises, or only on `Exception` as today.

**Today:** `fleet_loop` releases with `except Exception: lock.release(); raise` (`fleet_dispatch.py:2301-2303`), while the fleet process's own lock uses `except BaseException` (`fleet_dispatch.py:3266-3268`). `PassDeadlineExceeded` is a `BaseException` whose docstring promises lane locks release (`pass_deadline.py:67`), though today it is armed only inside the Lane body (`fleet_lanes.py:113-114`). `ByteRangeFileLock.release` is idempotent and swallows `OSError` (`file_lock.py:31-53`).

**Options:** (a) Release on `BaseException` and re-raise; no lock survives an interrupt or deadline in a live process; (b) keep `Exception`; a `BaseException` during the open holds the lock until garbage collection or process exit.

**Recommendation:** (a) Release on `BaseException` and re-raise, matching `fleet_dispatch.py:3266-3268`. Confidence: high.

**Why:** Release never raises, so the wider catch cannot mask the original exception, and it removes a dependence on garbage-collection timing if a deadline is ever armed earlier. No output changes. The cost is nil.

**Best case against:** Today only `KeyboardInterrupt` or `SystemExit` can fire in that window and both usually end the process, so the change guards a hypothetical future.

**Gates:** The `open_lane` body in step 11; can also be applied to today's line in any earlier PR.

**If wrong:** No cost found: the lock is released one step earlier on an already failing path.

### FRL-Q12. Registry readers left outside the shared parser
**Decide:** Whether the direct `fleet.json` readers the design leaves alone (merge preflight hook, dashboard sources, foreman, and the heartbeat script) ever switch to the shared `parse_registry`.

**Today:** The merge hook imports only the standard library at module level (`merge_preflight_hook.py:28-36`), and importing config pulls in about 100 modules. The dashboard reader already reports missing, corrupt or wrongly shaped files (`dashboard/sources.py:100-122`). The foreman (`foreman/collect.py:117-126`) accepts a blank root as the cwd, checks a relative `config_path` against the cwd, and catches only `(ConfigError, OSError)`, so a malformed YAML file raises out of a package whose rule is failures as values. `scripts/heartbeat_check.py:630-657` is a fourth reader that avoids importing the package and crashes on a non-mapping `repos` and a null root.

**Options:** (a) Never; each keeps its own parse; (b) foreman yes in a later issue, dashboard optional, hook and heartbeat no, with local fixes; (c) all in this migration; widens scope against the doc's non-goals and ADR-0008 and ADR-0010.

**Recommendation:** (b) Merge hook: no, fix locally (FRL-A3). Dashboard: not needed. Foreman: adopt `RegisteredRepo` in a later issue, and fix its uncaught YAML error now as a standalone defect. Heartbeat script: no `parse_registry`, but file a standalone fix so `load_repos` reports non-mapping shapes and non-string roots as an anomaly. Confidence: medium.

**Why:** The hook must fail closed fast on every merge-shaped call, and the config import chain is not worth it for a two-line fix. The foreman repeats exactly the cwd traps this design removes, and ADR-0010 makes it a client of the hub. The cost is two more small issues later.

**Best case against:** The original inventory missed the heartbeat script, which shares the cwd traps and crashes and cannot import the package; the recommendation was amended to add it.

**Gates:** Nothing in this migration; the single-reader guard in section 8 keeps all four on its allowlist.

**If wrong:** If the foreman is never converted, its blank-root and relative-path traps stay, reachable only through a hand-edited registry.

### FRL-A1. Land the defect fixes before the refactor decision
**Decide:** Whether the confirmed defect fixes land now as standalone PRs, separately from the go or no-go on the structural refactor (typed registry, Lane, opener: steps 4, 7, 9 to 13, 15).

**Today:** The doc presents the defects inside a 15-step plan and also argues for leaving the refactor alone (section 11). Steps 3, 5 and 6 work on raw-dict sites and do not need step 4, and FRL-A2, FRL-A3 and the heartbeat hardening are outside the doc. None of the defects needs the typed registry (reproduced at `cli.py:1462`, `1501`, `fleet_registry.py:93-97`).

**Options:** (a) Split: a fix track (step-1 pins, steps 3, 5, 6, FRL-A2, FRL-A3, the FRL-Q11 change, heartbeat hardening) lands now; (b) keep one ordered plan; fixes wait behind step 4; (c) fix nothing until the refactor is accepted.

**Recommendation:** (a) Split the plan: land the fix track now, one Worker per PR, each preceded by its pin, and decide the structural track afterwards. Confidence: high.

**Why:** The defects can abort the `fleet supervise` process, crash `fleet status` and every single-repo command, or run a Lane on the wrong repo, whatever happens to the refactor. Each fix is a few lines with a pin. The cost: some raw sites fixed now are rewritten again if the structural track proceeds, and each pin adds to the test surface it must convert.

**Best case against:** Steps 9 to 12 will rewrite the same lines, so standalone fixes and pins are partly duplicated effort.

**Gates:** Reorders the plan so steps 1, 3, 5, 6, FRL-A2 and FRL-A3 come before step 4.

**If wrong:** Small duplicated effort; no behaviour risk beyond each fix's own pin.

**Only you know:** Whether you want the drafted issues filed now; nothing has been written to GitHub.

**Unblocks:** `queue-commands-typeerror-null-root` (filed as issue 3338), `non-mapping-repos-crashes-readers` (filed as issue 3344), `live-count-blank-state-dir-is-cwd` (filed as issue 3349), `relative-config-path-two-meanings` (filed as issue 3350), `rootless-entry-runs-lane-on-cwd` (filed as issue 3348).

### FRL-A2. One bad repo config crashes the read-only fleet commands
**Decide:** Whether `fleet status`, `fleet review-queue` and `fleet operator-queue` widen their per-repo error handling to `except Exception` so a repo with a malformed `orchestrator.config.yaml` becomes an error row.

**Today:** All three raise `yaml.parser.ParserError` on one malformed repo config (reproduced), because the per-repo except tuple is `(RepoNotFoundError, ConfigError, GitHubError, OSError)` (`cli.py:1471`, `1510`; `fleet_status.py:189`). Wrapping YAML errors as `ConfigError` in the loader is ruled out by a pin (`tests/test_charlie_work_load_config.py:199-209`, issue #12). The api-worker report already contains this with `except Exception` (`fleet_dispatch.py:474-475`).

**Options:** (a) Widen to `except Exception` per repo; any one-repo failure becomes an error row; (b) add only `yaml.YAMLError`; narrower, but the next unexpected class crashes again; (c) leave it.

**Recommendation:** (a) Widen to `except Exception` in all three commands, with a pin per command, before step 7; `fleet status` keeps forwarding `BaseException` so a deadline refusal is still delivered. Describe the gain as "no traceback, other repos reported", not heartbeat isolation. Confidence: high.

**Why:** These commands exist to aggregate across repos while isolating per-repo failures, and this matches the containment the api-worker report adopted for the same bug. The cost: a programming error in one repo shows as an error row rather than a traceback. An error row still sets `ok=False`, so `fleet status` still exits non-zero and `scripts/heartbeat_check.py:706-708` still marks the whole fleet degraded.

**Best case against:** The heartbeat benefit originally claimed does not follow, since the exit code still flips; whether a broken repo config should go into a non-failing list (like stale) is a separate choice for you. The recommendation was amended to drop that claim.

**Gates:** Should land before step 7, so step 7's "same handler as today" stays correct.

**If wrong:** Crashes that surfaced bugs become error rows; narrowing again is one line.

**Unblocks:** `queue-commands-typeerror-null-root` (filed as issue 3338) (its Change says not to widen the except tuple; under this recommendation that line must be dropped, though its explicit rootless check is still needed for the blank-root case).

### FRL-A3. Merge preflight hook fails open on a damaged registry
**Decide:** Whether the merge preflight hook denies (returns None) when `repos` is not an object, when an entry is not an object, or when an entry's `repo_root` is not a non-empty string, and in which PR.

**Today:** `_load_fleet_roots` denies on an unreadable file or non-object top level, but for a non-object `repos`, a non-object entry or a rootless entry it silently drops it (`merge_preflight_hook.py:198-202`); reproduced: a list-valued `repos` returns `{}`. `{}` means nothing is fleet-managed, so merges to those repos pass undecided as out of scope (`merge_preflight_hook.py:566`, `612-613`), against the documented deny contract (`merge_preflight_hook.py:162-181`).

**Options:** (a) Deny for a non-mapping `repos` and non-mapping entries only; (b) deny for those and for entries whose `repo_root` is not a non-empty string; closes the rootless hole too; (c) leave it; a damaged registry silently turns the merge guard off.

**Recommendation:** (b) Fix it as a small standalone PR now, one test per shape, landed alongside or before step 3. Confidence: high.

**Why:** This is a fail-open in an authorization gate whose docstring already states the intended answer, and the fix keeps the hook import-light. Step 3 makes other readers treat the same shape as zero repos, and the hook must not follow them. The cost: while the registry is damaged, every merge-shaped call is denied until `fleet.json` is repaired; `charlie merge-authorize` remains the override.

**Best case against:** Fixing only non-object `repos` and entries leaves a rootless entry's repo unguarded; the recommendation was amended from (a) to (b).

**Gates:** Nothing in this migration; land with or before step 3.

**If wrong:** You see denials while the registry is damaged, with the documented override.
