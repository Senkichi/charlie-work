# Deepening survey: refactor step issues

Back to the [decision register](README.md).

On 2026-12-11 the Operator approved every recommendation in the register and asked for the refactor steps to be filed. This file maps each step of the eight designs to its issue. 147 step issues are filed, each with the Ready label and a `Blocked by` marker naming the issues it must land after, plus 5 gate issues (below). The plans were re-measured against `main` at 7873c27b before the issues were written, so several steps differ from the design docs: steps a defect fix already delivered are listed as done, steps a decision dropped are listed as dropped, and a few new units come from decisions and not from a numbered step.

How the issues were produced: one planner per design applied the decisions and re-read today's code; the eight plans were reconciled for shared files and ADR numbers; writers produced the issue text; one checker per series read every issue of the series together and fixed names and shapes that later issues take from earlier ones; a script then checked every issue for the repository's own dispatch gates, for cited paths that do not exist, and ran each embedded test on a clean checkout of `main` (13 embedded tests, each failing for the stated reason). Later issues in a chain describe earlier issues' output by contract, since that code did not exist when they were written.

## Gates

Five of the approved recommendations were staged approvals: go ahead with the first part, decide the rest on evidence. Each is a gate issue with the `human-action` label and no Ready label. The issues behind a gate are filed and Ready but carry a `Blocked by` marker naming the gate, so closing the gate releases them. Each gate states what to read and the go criteria.

| Gate | Decision | Waits on | Holds |
|---|---|---|---|
| [3569](https://github.com/Senkichi/charlie-work/issues/3569) reviewer-claim gate: go or no-go on the Review claim refactor once the parity table is in | RC-A2, RC-Q3 | [3566](https://github.com/Senkichi/charlie-work/issues/3566), [3567](https://github.com/Senkichi/charlie-work/issues/3567) | [3570](https://github.com/Senkichi/charlie-work/issues/3570), [3571](https://github.com/Senkichi/charlie-work/issues/3571), [3575](https://github.com/Senkichi/charlie-work/issues/3575), [3576](https://github.com/Senkichi/charlie-work/issues/3576), [3577](https://github.com/Senkichi/charlie-work/issues/3577), [3578](https://github.com/Senkichi/charlie-work/issues/3578), [3579](https://github.com/Senkichi/charlie-work/issues/3579), [3580](https://github.com/Senkichi/charlie-work/issues/3580), [3581](https://github.com/Senkichi/charlie-work/issues/3581), [3582](https://github.com/Senkichi/charlie-work/issues/3582), [3583](https://github.com/Senkichi/charlie-work/issues/3583) and what follows them |
| [3592](https://github.com/Senkichi/charlie-work/issues/3592) rework-launch-decision gate: go or no-go on rewriting the Rework classification after the pins are read | RLD-A1 | [3585](https://github.com/Senkichi/charlie-work/issues/3585), [3572](https://github.com/Senkichi/charlie-work/issues/3572) | [3593](https://github.com/Senkichi/charlie-work/issues/3593), [3594](https://github.com/Senkichi/charlie-work/issues/3594) and what follows them |
| [3556](https://github.com/Senkichi/charlie-work/issues/3556) local-merge-gate gate: go or no-go on rewriting the gate poll as gather, decide, apply | LMG-Q4 | [3538](https://github.com/Senkichi/charlie-work/issues/3538), [3539](https://github.com/Senkichi/charlie-work/issues/3539) | [3557](https://github.com/Senkichi/charlie-work/issues/3557), [3558](https://github.com/Senkichi/charlie-work/issues/3558) and what follows them |
| [3512](https://github.com/Senkichi/charlie-work/issues/3512) gh-argv-edge gate: go or no-go on converting the remaining gh.run callers and deleting the argv edge | GH-Q11 | [3511](https://github.com/Senkichi/charlie-work/issues/3511), [3504](https://github.com/Senkichi/charlie-work/issues/3504), [3505](https://github.com/Senkichi/charlie-work/issues/3505) | [3513](https://github.com/Senkichi/charlie-work/issues/3513), [3523](https://github.com/Senkichi/charlie-work/issues/3523), [3529](https://github.com/Senkichi/charlie-work/issues/3529), [3530](https://github.com/Senkichi/charlie-work/issues/3530), [3531](https://github.com/Senkichi/charlie-work/issues/3531), [3532](https://github.com/Senkichi/charlie-work/issues/3532), [3533](https://github.com/Senkichi/charlie-work/issues/3533), [3534](https://github.com/Senkichi/charlie-work/issues/3534) and what follows them |
| [3560](https://github.com/Senkichi/charlie-work/issues/3560) reconcile-readonly gate: confirm the soak evidence and the Devin watchdog config before Reconcile stops killing Workers | REC-Q1, REC-Q7 | [3459](https://github.com/Senkichi/charlie-work/issues/3459), [3525](https://github.com/Senkichi/charlie-work/issues/3525), [3528](https://github.com/Senkichi/charlie-work/issues/3528) | [3561](https://github.com/Senkichi/charlie-work/issues/3561) and what follows them |

## Things only the Operator can do

- Close each gate issue (or decline it) once its evidence is in.
- Apply the `collect-gate-exempt` label to the PRs that retire test leaves. The issues that say their PR needs it: [3460](https://github.com/Senkichi/charlie-work/issues/3460), [3464](https://github.com/Senkichi/charlie-work/issues/3464), [3488](https://github.com/Senkichi/charlie-work/issues/3488), [3501](https://github.com/Senkichi/charlie-work/issues/3501), [3509](https://github.com/Senkichi/charlie-work/issues/3509), [3510](https://github.com/Senkichi/charlie-work/issues/3510), [3532](https://github.com/Senkichi/charlie-work/issues/3532), [3534](https://github.com/Senkichi/charlie-work/issues/3534), [3546](https://github.com/Senkichi/charlie-work/issues/3546), [3562](https://github.com/Senkichi/charlie-work/issues/3562). A Worker cannot apply that label, so those PRs wait at a red collect-only check until it is applied.
- The reconcile-readonly gate needs two facts from the host: the watchdog config of every repo that runs Devin Workers, and the soak evidence.

## Numbers assigned across the series

New ADRs: 0011 in [3507](https://github.com/Senkichi/charlie-work/issues/3507); 0012 in [3573](https://github.com/Senkichi/charlie-work/issues/3573); 0013 in [3491](https://github.com/Senkichi/charlie-work/issues/3491); 0014 in [3492](https://github.com/Senkichi/charlie-work/issues/3492); 0015 in [3578](https://github.com/Senkichi/charlie-work/issues/3578); 0016 in [3561](https://github.com/Senkichi/charlie-work/issues/3561). Each issue tells its Worker to take the next free number above 0016 if its number is taken by then.

## Git probes

Design: [`../2026-12-11-deepening-git-probes.md`](../2026-12-11-deepening-git-probes.md), section 9. Decisions: [`git-probes.md`](git-probes.md).

| Unit | Issue | What the PR does | Design step | Lands after |
|---|---|---|---|---|
| 01 | [3514](https://github.com/Senkichi/charlie-work/issues/3514) | resolve the default branch fail-closed when git remote get-url origin cannot answer |  |  |
| 02 | [3535](https://github.com/Senkichi/charlie-work/issues/3535) | stop a failed remote head probe from counting as head progress in the orphan redispatch cap |  |  |
| 03 | [3506](https://github.com/Senkichi/charlie-work/issues/3506) | characterize today's git probe readings at the sites the migration touches (tests only) | 1 |  |
| 04 | [3451](https://github.com/Senkichi/charlie-work/issues/3451) | move the five _run_remote_captured test patches onto worktree.run_captured (tests only) | 2 |  |
| 05 | [3507](https://github.com/Senkichi/charlie-work/issues/3507) | ADR for typed git probes with inconclusive answers, and the Git probe entry in CONTEXT.md | 3 |  |
| 06 | [3515](https://github.com/Senkichi/charlie-work/issues/3515) | move the retried remote-read runner into git_retry.run_remote_read | 4 | [3514](https://github.com/Senkichi/charlie-work/issues/3514) |
| 07 | [3508](https://github.com/Senkichi/charlie-work/issues/3508) | add git_probes local probes with main_ci_reclaim as its first client | 5 | [3506](https://github.com/Senkichi/charlie-work/issues/3506), [3507](https://github.com/Senkichi/charlie-work/issues/3507) |
| 08 | [3540](https://github.com/Senkichi/charlie-work/issues/3540) | Local path and main-sync git questions go through git_probes with their own timeouts | 10 | [3508](https://github.com/Senkichi/charlie-work/issues/3508), [3538](https://github.com/Senkichi/charlie-work/issues/3538), [3539](https://github.com/Senkichi/charlie-work/issues/3539) |
| 09 | [3516](https://github.com/Senkichi/charlie-work/issues/3516) | worktree.py binds a git_probes client and moves ancestry, commit-exists and local-tip sites | 6 | [3508](https://github.com/Senkichi/charlie-work/issues/3508), [3515](https://github.com/Senkichi/charlie-work/issues/3515) |
| 10 | [3517](https://github.com/Senkichi/charlie-work/issues/3517) | remote-ahead and salvage commit counts use git_probes with per-stage policy kept | 7 | [3516](https://github.com/Senkichi/charlie-work/issues/3516) |
| 11 | [3518](https://github.com/Senkichi/charlie-work/issues/3518) | reset guard, recovery and inspection commit counts use git_probes with readings kept | 7 | [3517](https://github.com/Senkichi/charlie-work/issues/3517) |
| 12 | [3519](https://github.com/Senkichi/charlie-work/issues/3519) | add remote_branch_tip and fetch_origin and move the worktree remote reads onto them | 8 | [3451](https://github.com/Senkichi/charlie-work/issues/3451), [3518](https://github.com/Senkichi/charlie-work/issues/3518) |
| 13 | [3520](https://github.com/Senkichi/charlie-work/issues/3520) | move the porcelain v2 status parser into git_probes.dirty_paths | 9 | [3519](https://github.com/Senkichi/charlie-work/issues/3519) |
| 14 | [3521](https://github.com/Senkichi/charlie-work/issues/3521) | add push_to_origin with a typed push status; move push_branch and the stranded-tip push | 11 | [3451](https://github.com/Senkichi/charlie-work/issues/3451), [3520](https://github.com/Senkichi/charlie-work/issues/3520) |
| 15 | [3522](https://github.com/Senkichi/charlie-work/issues/3522) | move the archive, PR-lane, review-checkout and worktree fetch sites onto git_probes | 12 | [3521](https://github.com/Senkichi/charlie-work/issues/3521) |
| 16 | [3541](https://github.com/Senkichi/charlie-work/issues/3541) | add a shrink-only guard on inline probe argv outside git_probes |  | [3522](https://github.com/Senkichi/charlie-work/issues/3522) |
| 17 | [3542](https://github.com/Senkichi/charlie-work/issues/3542) | salvage push reads the remote branch once | 16 | [3522](https://github.com/Senkichi/charlie-work/issues/3522) |
| 18 | [3543](https://github.com/Senkichi/charlie-work/issues/3543) | salvage retry treats a failed read-back after an accepted push as transient | 19 | [3542](https://github.com/Senkichi/charlie-work/issues/3542) |
| 19 | [3544](https://github.com/Senkichi/charlie-work/issues/3544) | retry the remote-ahead fallback fetch and report the fetch error when it fails |  | [3543](https://github.com/Senkichi/charlie-work/issues/3543) |
| 20 | [3545](https://github.com/Senkichi/charlie-work/issues/3545) | ask salvage_branch_reachable_from_main's ancestry question as one local probe |  | [3544](https://github.com/Senkichi/charlie-work/issues/3544) |
| 21 | [3546](https://github.com/Senkichi/charlie-work/issues/3546) | retire unused git wrappers, drop main_ci_reclaim pre-checks, fold characterization tests | 20 | [3511](https://github.com/Senkichi/charlie-work/issues/3511), [3540](https://github.com/Senkichi/charlie-work/issues/3540), [3541](https://github.com/Senkichi/charlie-work/issues/3541), [3545](https://github.com/Senkichi/charlie-work/issues/3545) |
| 22 | [3547](https://github.com/Senkichi/charlie-work/issues/3547) | add a three-valued has_origin probe and move the has-origin helpers onto it |  | [3546](https://github.com/Senkichi/charlie-work/issues/3546) |

Not filed:

- Already on `main` (step 13): reset guard refuses when the commit count probe fails. Delivered by [3355](https://github.com/Senkichi/charlie-work/issues/3355).
- Already on `main` (step 14): recovery reads an undetermined count as has-commits. Delivered by [3345](https://github.com/Senkichi/charlie-work/issues/3345).
- Already on `main` (step 15): rework attach refuses on an inconclusive ancestry probe. Delivered by [3347](https://github.com/Senkichi/charlie-work/issues/3347).
- Already on `main` (step 16): salvage push names a failed ancestry probe as transient. Delivered by [3346](https://github.com/Senkichi/charlie-work/issues/3346).
- Dropped (step 17): Local path merge does not merge on an undetermined fast-forward check. GIT-Q6 reversed the step: keep the --no-ff route in local_lane.merge_branch_into_base; the next action is itself an authoritative git check.
- Already on `main` (step 18): reset guard tells an unfetched remote tip from a failed probe. Delivered by [3356](https://github.com/Senkichi/charlie-work/issues/3356).

## Fleet registry and Lane opener

Design: [`../2026-12-11-deepening-fleet-registry-lane.md`](../2026-12-11-deepening-fleet-registry-lane.md), section 9. Decisions: [`fleet-registry-lane.md`](fleet-registry-lane.md).

| Unit | Issue | What the PR does | Design step | Lands after |
|---|---|---|---|---|
| 00 | [3465](https://github.com/Senkichi/charlie-work/issues/3465) | skip and report a non-object fleet.json entry instead of crashing the Fleet pass |  |  |
| 01 | [3466](https://github.com/Senkichi/charlie-work/issues/3466) | make one repo's config failure an error row in the three read-only fleet commands |  |  |
| 02 | [3467](https://github.com/Senkichi/charlie-work/issues/3467) | deny merges in the preflight hook when a fleet.json entry or its repos is malformed |  |  |
| 03 | [3468](https://github.com/Senkichi/charlie-work/issues/3468) | release the per-repo lock on BaseException when building a Fleet pass Lane fails |  |  |
| 04 | [3469](https://github.com/Senkichi/charlie-work/issues/3469) | report malformed fleet.json entries as a heartbeat anomaly and anchor config_path |  |  |
| 05 | [3470](https://github.com/Senkichi/charlie-work/issues/3470) | return a failure value when a foreman repo's config is not valid YAML |  |  |
| 06 | [3471](https://github.com/Senkichi/charlie-work/issues/3471) | pin the registry caller policies on a temp-dir fleet.json without string patches | 1 |  |
| 07 | [3472](https://github.com/Senkichi/charlie-work/issues/3472) | pin the Fleet pass lane-open disposition table with a real fleet_loop | 2 |  |
| 08 | [3473](https://github.com/Senkichi/charlie-work/issues/3473) | characterize the retirement derivations against one parity table | 14 |  |
| 09 | [3474](https://github.com/Senkichi/charlie-work/issues/3474) | heartbeat check reads retirement with the in-package entry_is_retired rule |  | [3469](https://github.com/Senkichi/charlie-work/issues/3469), [3473](https://github.com/Senkichi/charlie-work/issues/3473) |
| 10 | [3475](https://github.com/Senkichi/charlie-work/issues/3475) | add the typed Fleet registry module and move three read-only consumers onto it | 4 | [3465](https://github.com/Senkichi/charlie-work/issues/3465), [3466](https://github.com/Senkichi/charlie-work/issues/3466), [3467](https://github.com/Senkichi/charlie-work/issues/3467), [3471](https://github.com/Senkichi/charlie-work/issues/3471) |
| 11 | [3476](https://github.com/Senkichi/charlie-work/issues/3476) | fleet status, queue commands and sibling-clone guard read the typed registry | 7 | [3466](https://github.com/Senkichi/charlie-work/issues/3466), [3475](https://github.com/Senkichi/charlie-work/issues/3475) |
| 12 | [3477](https://github.com/Senkichi/charlie-work/issues/3477) | read-only fleet commands load the recorded config_path and get the fleet dir override | 8 | [3476](https://github.com/Senkichi/charlie-work/issues/3476) |
| 13 | [3478](https://github.com/Senkichi/charlie-work/issues/3478) | fleet_dispatch walkers read the typed registry | 9 | [3468](https://github.com/Senkichi/charlie-work/issues/3468), [3475](https://github.com/Senkichi/charlie-work/issues/3475) |
| 14 | [3479](https://github.com/Senkichi/charlie-work/issues/3479) | live-count walker and count_fleet_runners read the typed registry | 9 | [3475](https://github.com/Senkichi/charlie-work/issues/3475) |
| 15 | [3480](https://github.com/Senkichi/charlie-work/issues/3480) | env strip, doctor and dashboard theme drift read the typed registry | 9 | [3475](https://github.com/Senkichi/charlie-work/issues/3475) |
| 16 | [3481](https://github.com/Senkichi/charlie-work/issues/3481) | config-retirement sweep reads the typed registry; add the single-reader guard | 9 | [3476](https://github.com/Senkichi/charlie-work/issues/3476), [3478](https://github.com/Senkichi/charlie-work/issues/3478), [3479](https://github.com/Senkichi/charlie-work/issues/3479), [3480](https://github.com/Senkichi/charlie-work/issues/3480) |
| 17 | [3482](https://github.com/Senkichi/charlie-work/issues/3482) | load the foreman's repo through RegisteredRepo, never from the working directory |  | [3470](https://github.com/Senkichi/charlie-work/issues/3470), [3475](https://github.com/Senkichi/charlie-work/issues/3475), [3481](https://github.com/Senkichi/charlie-work/issues/3481) |
| 18 | [3483](https://github.com/Senkichi/charlie-work/issues/3483) | make the Lane body take a Lane built with Lane.adopt | 10 | [3472](https://github.com/Senkichi/charlie-work/issues/3472), [3475](https://github.com/Senkichi/charlie-work/issues/3475), [3478](https://github.com/Senkichi/charlie-work/issues/3478) |
| 19 | [3484](https://github.com/Senkichi/charlie-work/issues/3484) | add the Lane opener open_lane with LaneSkipped and strict late-bound ports | 11 | [3481](https://github.com/Senkichi/charlie-work/issues/3481), [3483](https://github.com/Senkichi/charlie-work/issues/3483) |
| 20 | [3492](https://github.com/Senkichi/charlie-work/issues/3492) | fleet_loop opens Lanes through the Lane opener; ADR on the per-repo lock lifetime | 12 | [3481](https://github.com/Senkichi/charlie-work/issues/3481), [3484](https://github.com/Senkichi/charlie-work/issues/3484), [3491](https://github.com/Senkichi/charlie-work/issues/3491) |
| 21 | [3493](https://github.com/Senkichi/charlie-work/issues/3493) | move tests/test_fleet_dispatch_loop.py onto a temp-dir fleet.json and the Lane opener | 12 | [3492](https://github.com/Senkichi/charlie-work/issues/3492) |
| 22 | [3494](https://github.com/Senkichi/charlie-work/issues/3494) | move the fleet_loop pass and error test files onto the Lane opener | 12 | [3492](https://github.com/Senkichi/charlie-work/issues/3492) |
| 23 | [3495](https://github.com/Senkichi/charlie-work/issues/3495) | move the concurrency, deadline and overrun fleet_loop tests onto the Lane opener | 12 | [3492](https://github.com/Senkichi/charlie-work/issues/3492) |
| 24 | [3496](https://github.com/Senkichi/charlie-work/issues/3496) | move the notify, stop and pause-override fleet_loop tests onto the Lane opener | 12 | [3492](https://github.com/Senkichi/charlie-work/issues/3492) |
| 25 | [3497](https://github.com/Senkichi/charlie-work/issues/3497) | move the retirement, stale-entry and api-worker fleet tests onto the Lane opener | 12 | [3492](https://github.com/Senkichi/charlie-work/issues/3492) |
| 26 | [3498](https://github.com/Senkichi/charlie-work/issues/3498) | move the three fleet_loop wiring test files onto the Lane opener | 12 | [3492](https://github.com/Senkichi/charlie-work/issues/3492) |
| 27 | [3499](https://github.com/Senkichi/charlie-work/issues/3499) | read the typed Fleet registry in the Reap sweep while keeping its own construction |  | [3492](https://github.com/Senkichi/charlie-work/issues/3492) |
| 28 | [3500](https://github.com/Senkichi/charlie-work/issues/3500) | move the stale-entry prune into fleet_registry_touch.py next to the last_seen bump | 15 | [3492](https://github.com/Senkichi/charlie-work/issues/3492) |
| 29 | [3501](https://github.com/Senkichi/charlie-work/issues/3501) | delete the fleet_loop tests left without a successor by the Lane opener conversions | 12 | [3493](https://github.com/Senkichi/charlie-work/issues/3493), [3494](https://github.com/Senkichi/charlie-work/issues/3494), [3495](https://github.com/Senkichi/charlie-work/issues/3495), [3496](https://github.com/Senkichi/charlie-work/issues/3496), [3497](https://github.com/Senkichi/charlie-work/issues/3497), [3498](https://github.com/Senkichi/charlie-work/issues/3498) |
| 30 | [3502](https://github.com/Senkichi/charlie-work/issues/3502) | remove the transitional late binding, load= and _select_repos | 13 | [3493](https://github.com/Senkichi/charlie-work/issues/3493), [3494](https://github.com/Senkichi/charlie-work/issues/3494), [3495](https://github.com/Senkichi/charlie-work/issues/3495), [3496](https://github.com/Senkichi/charlie-work/issues/3496), [3497](https://github.com/Senkichi/charlie-work/issues/3497), [3498](https://github.com/Senkichi/charlie-work/issues/3498), [3499](https://github.com/Senkichi/charlie-work/issues/3499), [3500](https://github.com/Senkichi/charlie-work/issues/3500), [3501](https://github.com/Senkichi/charlie-work/issues/3501) |

Not filed:

- Already on `main` (step 3): treat a non-mapping repos field as an empty registry. Delivered by [3344](https://github.com/Senkichi/charlie-work/issues/3344).
- Already on `main` (step 5): a rootless registry entry is a stale entry, never the cwd. Delivered by [3348](https://github.com/Senkichi/charlie-work/issues/3348), [3338](https://github.com/Senkichi/charlie-work/issues/3338).
- Already on `main` (step 6): a blank state_dir in the live-count walker is derived, never the cwd. Delivered by [3349](https://github.com/Senkichi/charlie-work/issues/3349).
- Already on `main` (step 14): anchor a relative config_path at repo_root on the registry read sites. Delivered by [3350](https://github.com/Senkichi/charlie-work/issues/3350).

## Rework launch decision

Design: [`../2026-12-11-deepening-rework-launch-decision.md`](../2026-12-11-deepening-rework-launch-decision.md), section 9. Decisions: [`rework-launch-decision.md`](rework-launch-decision.md).

| Unit | Issue | What the PR does | Design step | Lands after |
|---|---|---|---|---|
| 01 | [3584](https://github.com/Senkichi/charlie-work/issues/3584) | lower the write-gate baselines of state_dispatch_rework.py and dispatch_state.py | 0 |  |
| 02 | [3585](https://github.com/Senkichi/charlie-work/issues/3585) | pin Rework dry-run versus live parity, effect order, result keys and lock scope | 1 |  |
| 03 | [3572](https://github.com/Senkichi/charlie-work/issues/3572) | pin every restart intensity cap comparison at its boundary as main has it | 2 |  |
| 04 | [3586](https://github.com/Senkichi/charlie-work/issues/3586) | pass the snapshot's operator-claim set to _is_dispatchable in the fresh dry-run |  |  |
| 05 | [3587](https://github.com/Senkichi/charlie-work/issues/3587) | reset redispatch_at when a worker_death_loop Escalation is auto-cleared |  | [3572](https://github.com/Senkichi/charlie-work/issues/3572) |
| 06 | [3573](https://github.com/Senkichi/charlie-work/issues/3573) | add restart_intensity as the cap comparison owner for the sweep's pure verdicts | 3 | [3535](https://github.com/Senkichi/charlie-work/issues/3535), [3572](https://github.com/Senkichi/charlie-work/issues/3572) |
| 07 | [3588](https://github.com/Senkichi/charlie-work/issues/3588) | sweep restore and pre-review route ask restart_intensity for their cap verdicts | 7 | [3573](https://github.com/Senkichi/charlie-work/issues/3573), [3587](https://github.com/Senkichi/charlie-work/issues/3587) |
| 08 | [3589](https://github.com/Senkichi/charlie-work/issues/3589) | a provider-throttle death at the no-open-PR reclaim never escalates on the cap |  | [3524](https://github.com/Senkichi/charlie-work/issues/3524), [3588](https://github.com/Senkichi/charlie-work/issues/3588) |
| 09 | [3590](https://github.com/Senkichi/charlie-work/issues/3590) | the launch recorder and launch-success cap ask restart_intensity, with a guard | 8 | [3573](https://github.com/Senkichi/charlie-work/issues/3573), [3584](https://github.com/Senkichi/charlie-work/issues/3584), [3588](https://github.com/Senkichi/charlie-work/issues/3588) |
| 10 | [3591](https://github.com/Senkichi/charlie-work/issues/3591) | extract the fresh dispatch State cache exclusion scan shared by dry-run and live | 9 | [3584](https://github.com/Senkichi/charlie-work/issues/3584), [3586](https://github.com/Senkichi/charlie-work/issues/3586) |
| 11 | [3574](https://github.com/Senkichi/charlie-work/issues/3574) | move the Restart intensity window readers into restart_intensity verbatim | 11 | [3573](https://github.com/Senkichi/charlie-work/issues/3573) |
| 12 | [3593](https://github.com/Senkichi/charlie-work/issues/3593) | add rework_launch and adopt it in the Rework dry-run classification | 4 | [3572](https://github.com/Senkichi/charlie-work/issues/3572), [3573](https://github.com/Senkichi/charlie-work/issues/3573), [3584](https://github.com/Senkichi/charlie-work/issues/3584), [3585](https://github.com/Senkichi/charlie-work/issues/3585), [3590](https://github.com/Senkichi/charlie-work/issues/3590), [3592](https://github.com/Senkichi/charlie-work/issues/3592) |
| 13 | [3594](https://github.com/Senkichi/charlie-work/issues/3594) | adopt rework_launch in the live Rework classification with remedy requests | 5 | [3592](https://github.com/Senkichi/charlie-work/issues/3592), [3593](https://github.com/Senkichi/charlie-work/issues/3593) |
| 14 | [3595](https://github.com/Senkichi/charlie-work/issues/3595) | unify the no-op and death-loop cap precedence on death loop first |  | [3574](https://github.com/Senkichi/charlie-work/issues/3574), [3587](https://github.com/Senkichi/charlie-work/issues/3587), [3588](https://github.com/Senkichi/charlie-work/issues/3588), [3594](https://github.com/Senkichi/charlie-work/issues/3594) |
| gate | [3592](https://github.com/Senkichi/charlie-work/issues/3592) | go or no-go on rewriting the Rework classification after the pins are read |  | [3572](https://github.com/Senkichi/charlie-work/issues/3572), [3585](https://github.com/Senkichi/charlie-work/issues/3585) |

Not filed:

- Dropped (step 6): retire the 13 mirrored end-to-end Rework tests. RLD-Q1: the Operator declined the collect-gate-exempt label this round; step 6 is skipped and all 13 tests stay. Revisit only the four dry-run mirrors after units 12 and 13 run green and only if the parity file covers each mirror row; not filed now.
- Already on `main` (step 10): the fresh dispatch dry-run excludes issues the State cache marks dispatch-blocked. Delivered by [3340](https://github.com/Senkichi/charlie-work/issues/3340).

## Local merge gate

Design: [`../2026-12-11-deepening-local-merge-gate.md`](../2026-12-11-deepening-local-merge-gate.md), section 8. Decisions: [`local-merge-gate.md`](local-merge-gate.md).

| Unit | Issue | What the PR does | Design step | Lands after |
|---|---|---|---|---|
| 02 | [3536](https://github.com/Senkichi/charlie-work/issues/3536) | reap exited suite runners in the gate fixture's _wait_pid_dead so POSIX hosts pass |  |  |
| 03 | [3548](https://github.com/Senkichi/charlie-work/issues/3548) | register the local_merge_gate_result_reused Event kind at level info |  |  |
| 04 | [3549](https://github.com/Senkichi/charlie-work/issues/3549) | scan _local_gate_event call sites in the Event kind scanner, honouring explicit levels |  | [3548](https://github.com/Senkichi/charlie-work/issues/3548) |
| 05 | [3550](https://github.com/Senkichi/charlie-work/issues/3550) | route the gate Escalation through _escalate_issue(pr_number=...) and drop merge_alert |  |  |
| 06 | [3551](https://github.com/Senkichi/charlie-work/issues/3551) | add Local merge gate, Gate claim and Gate episode to CONTEXT.md |  |  |
| 07 | [3461](https://github.com/Senkichi/charlie-work/issues/3461) | add retired-id lists to the host-read and escalated-blocked per-path scans | 2 |  |
| 08 | [3537](https://github.com/Senkichi/charlie-work/issues/3537) | add the gate write journal and a shared scrubbing fake launch, and pin the launch scrub | 1 | [3536](https://github.com/Senkichi/charlie-work/issues/3536) |
| 09 | [3538](https://github.com/Senkichi/charlie-work/issues/3538) | pin today's gate behaviour in a characterization table driven by _local_merge_approved | 1 | [3537](https://github.com/Senkichi/charlie-work/issues/3537) |
| 10 | [3539](https://github.com/Senkichi/charlie-work/issues/3539) | pin the remaining counter resets, probe read order, crash windows and claim key shapes | 1 | [3537](https://github.com/Senkichi/charlie-work/issues/3537) |
| 11 | [3552](https://github.com/Senkichi/charlie-work/issues/3552) | rewrite seven slow gate tests onto seeded claims and the fake Host port | 12 | [3537](https://github.com/Senkichi/charlie-work/issues/3537) |
| 12 | [3462](https://github.com/Senkichi/charlie-work/issues/3462) | move the suite outcome classifier into a new local_gate package | 3 | [3461](https://github.com/Senkichi/charlie-work/issues/3461) |
| 13 | [3553](https://github.com/Senkichi/charlie-work/issues/3553) | add the gate claim codec and make _local_gate_launch take a required GateCounters | 4 | [3462](https://github.com/Senkichi/charlie-work/issues/3462), [3538](https://github.com/Senkichi/charlie-work/issues/3538), [3539](https://github.com/Senkichi/charlie-work/issues/3539), [3550](https://github.com/Senkichi/charlie-work/issues/3550) |
| 14 | [3554](https://github.com/Senkichi/charlie-work/issues/3554) | replace _local_gate_abort_streak_tick with a pure decide_left_approved step | 6 | [3553](https://github.com/Senkichi/charlie-work/issues/3553) |
| 15 | [3555](https://github.com/Senkichi/charlie-work/issues/3555) | carry relaunch counters to the end of a gate episode; resync a stale green pairing |  | [3365](https://github.com/Senkichi/charlie-work/issues/3365), [3539](https://github.com/Senkichi/charlie-work/issues/3539), [3554](https://github.com/Senkichi/charlie-work/issues/3554) |
| 16 | [3557](https://github.com/Senkichi/charlie-work/issues/3557) | gather, decide and apply the no-result half of the claimed-record poll | 7 | [3538](https://github.com/Senkichi/charlie-work/issues/3538), [3539](https://github.com/Senkichi/charlie-work/issues/3539), [3555](https://github.com/Senkichi/charlie-work/issues/3555), [3556](https://github.com/Senkichi/charlie-work/issues/3556) |
| 17 | [3558](https://github.com/Senkichi/charlie-work/issues/3558) | move the result half into decide and delete _local_gate_resolve_result | 8 | [3461](https://github.com/Senkichi/charlie-work/issues/3461), [3556](https://github.com/Senkichi/charlie-work/issues/3556), [3557](https://github.com/Senkichi/charlie-work/issues/3557) |
| gate | [3556](https://github.com/Senkichi/charlie-work/issues/3556) | go or no-go on rewriting the gate poll as gather, decide, apply |  | [3538](https://github.com/Senkichi/charlie-work/issues/3538), [3539](https://github.com/Senkichi/charlie-work/issues/3539) |

Not filed:

- Dropped (from a decision): correct the design doc's factual slips and record the approved decisions before issues are cut. The design docs live on the survey's own branch; the coordinator amends them there. Not a Worker unit.
- Already on `main` (step 5): carry all three relaunch counters across orphan, resync and reuse settles. Delivered by [3365](https://github.com/Senkichi/charlie-work/issues/3365), [3364](https://github.com/Senkichi/charlie-work/issues/3364), [3337](https://github.com/Senkichi/charlie-work/issues/3337).
- Dropped (step 9): move the launch chain (_local_gate_launch, _local_gate_try_reuse, _local_gate_adopt, _local_gate_live_runner_meta) to local_gate/apply_launch.py and delete local_gate_result_reuse.py. LMG-Q4 defers steps 9 to 11; revisit only if steps 7 and 8 land and the Operator approves the full end state. LMG-Q10 then adds an ADR with step 9.
- Dropped (step 10): move the finalize, landed and Rework halves to local_gate/apply_settle.py and delete local_gate_finalize.py, local_landed_finalize.py and local_merge_rework.py. LMG-Q4 defers steps 9 to 11; revisit only if steps 7 and 8 land and the Operator approves the full end state. LMG-Q10 then adds an ADR with step 9.
- Dropped (step 11): move the walk into run_gate_pass and delete the remaining gate members and the kind-scanner forwarding entries. LMG-Q4 defers steps 9 to 11; revisit only if steps 7 and 8 land and the Operator approves the full end state. LMG-Q10 then adds an ADR with step 9.
- Dropped (step 12): retire the compatibility aliases, point test imports at charlie_work.local_gate and rename the characterization file. The non-test half of doc step 12 closes the full end state that LMG-Q4 defers; the slow-test rewrite half moved to local-merge-gate-11 under LMG-Q6.

## Read-only Reconcile

Design: [`../2026-12-11-deepening-reconcile-readonly.md`](../2026-12-11-deepening-reconcile-readonly.md), section 9. Decisions: [`reconcile-readonly.md`](reconcile-readonly.md).

| Unit | Issue | What the PR does | Design step | Lands after |
|---|---|---|---|---|
| 01 | [3526](https://github.com/Senkichi/charlie-work/issues/3526) | pin the Reconcile round's drift order, repairs, Events and PR list read count | 1 |  |
| 02 | [3524](https://github.com/Senkichi/charlie-work/issues/3524) | record the dead-worker sweep's outcome for each dead-Worker case Reconcile handles | 2 |  |
| 03 | [3458](https://github.com/Senkichi/charlie-work/issues/3458) | skip issue_active_label_no_open_pr while the issue's Worker Sidecar still exists |  |  |
| 04 | [3459](https://github.com/Senkichi/charlie-work/issues/3459) | Supervisor owns the launch-stall Tripwire, bounded to the launch window | 5 | [3458](https://github.com/Senkichi/charlie-work/issues/3458) |
| 05 | [3525](https://github.com/Senkichi/charlie-work/issues/3525) | charlie mop-up --fix runs the dead-worker sweep and Reconcile skips its own copy | 6 | [3459](https://github.com/Senkichi/charlie-work/issues/3459), [3524](https://github.com/Senkichi/charlie-work/issues/3524) |
| 06 | [3527](https://github.com/Senkichi/charlie-work/issues/3527) | one clock sample per detection round and drop the unreachable truncation blocks | 10 | [3458](https://github.com/Senkichi/charlie-work/issues/3458), [3526](https://github.com/Senkichi/charlie-work/issues/3526) |
| 07 | [3528](https://github.com/Senkichi/charlie-work/issues/3528) | gather one PR and issue snapshot per Reconcile detection round | 11 | [3525](https://github.com/Senkichi/charlie-work/issues/3525), [3526](https://github.com/Senkichi/charlie-work/issues/3526), [3527](https://github.com/Senkichi/charlie-work/issues/3527) |
| 08 | [3559](https://github.com/Senkichi/charlie-work/issues/3559) | validate merge-queue wedge branch bindings against the round's issue snapshot |  | [3528](https://github.com/Senkichi/charlie-work/issues/3528) |
| 09 | [3561](https://github.com/Senkichi/charlie-work/issues/3561) | Reconcile stops killing Workers on every path; record the read-only ADR | 7, 4 | [3459](https://github.com/Senkichi/charlie-work/issues/3459), [3525](https://github.com/Senkichi/charlie-work/issues/3525), [3528](https://github.com/Senkichi/charlie-work/issues/3528), [3560](https://github.com/Senkichi/charlie-work/issues/3560) |
| 10 | [3562](https://github.com/Senkichi/charlie-work/issues/3562) | delete Reconcile's dead-Worker copy, its five drift kinds and reconcile_salvage.py | 8 | [3549](https://github.com/Senkichi/charlie-work/issues/3549), [3559](https://github.com/Senkichi/charlie-work/issues/3559), [3561](https://github.com/Senkichi/charlie-work/issues/3561) |
| 11 | [3563](https://github.com/Senkichi/charlie-work/issues/3563) | delete the dead-session transition flags and eight Worker-only DriftItem fields | 9 | [3562](https://github.com/Senkichi/charlie-work/issues/3562) |
| gate | [3560](https://github.com/Senkichi/charlie-work/issues/3560) | confirm the soak evidence and the Devin watchdog config before Reconcile stops killing Workers |  | [3459](https://github.com/Senkichi/charlie-work/issues/3459), [3525](https://github.com/Senkichi/charlie-work/issues/3525), [3528](https://github.com/Senkichi/charlie-work/issues/3528) |

Not filed:

- Already on `main` (step 1): pin read-only and dry-run Reconcile host effects and the once-per-command probe counter. Delivered by [3343](https://github.com/Senkichi/charlie-work/issues/3343), [3336](https://github.com/Senkichi/charlie-work/issues/3336).
- Already on `main` (step 3): requeue-cap check reads the State cache in hand. Delivered by [3335](https://github.com/Senkichi/charlie-work/issues/3335).
- Already on `main` (step 4): interim host_effects guard for read-only and dry-run Reconcile. Delivered by [3343](https://github.com/Senkichi/charlie-work/issues/3343), [3336](https://github.com/Senkichi/charlie-work/issues/3336).
- Dropped (step 12): split detect_drift into pr_pass, issue_pass and state_entry_pass. REC-Q9: stop after step 11; park steps 12 and 13 until the golden has held across a few unrelated reconcile.py changes. Not filed now.
- Dropped (step 13): apply_fixes as a handler table. REC-Q9: stop after step 11; park steps 12 and 13 until the golden has held across a few unrelated reconcile.py changes. Not filed now.

## Adapter launch phases

Design: [`../2026-12-11-deepening-adapter-launch-phases.md`](../2026-12-11-deepening-adapter-launch-phases.md), section 9. Decisions: [`adapter-launch-phases.md`](adapter-launch-phases.md).

| Unit | Issue | What the PR does | Design step | Lands after |
|---|---|---|---|---|
| 01 | [3443](https://github.com/Senkichi/charlie-work/issues/3443) | add Terminal record, Writer marker and Review checkout to the CONTEXT.md glossary |  |  |
| 03 | [3444](https://github.com/Senkichi/charlie-work/issues/3444) | pin the checkout-failure and checkout-teardown matrices for both launch functions | 1 |  |
| 04 | [3445](https://github.com/Senkichi/charlie-work/issues/3445) | pin the post-spawn launch tail at its three sites | 5 |  |
| 05 | [3446](https://github.com/Senkichi/charlie-work/issues/3446) | pin the fate-side Sidecar writer; add SidecarAccess terminal_suffix, failure_source | 9 |  |
| 06 | [3447](https://github.com/Senkichi/charlie-work/issues/3447) | recovery seeding treats an undecodable Sidecar as no counter instead of raising |  |  |
| 07 | [3448](https://github.com/Senkichi/charlie-work/issues/3448) | both launch functions raise one shared missing head_sha error text | 2 | [3444](https://github.com/Senkichi/charlie-work/issues/3444), [3447](https://github.com/Senkichi/charlie-work/issues/3447) |
| 08 | [3449](https://github.com/Senkichi/charlie-work/issues/3449) | extract adapter_launch.checkout and call it from both launch functions | 3 | [3443](https://github.com/Senkichi/charlie-work/issues/3443), [3448](https://github.com/Senkichi/charlie-work/issues/3448) |
| 09 | [3450](https://github.com/Senkichi/charlie-work/issues/3450) | move recovery seeding and the attempt-snapshot merge into adapter_launch.checkout | 4 | [3449](https://github.com/Senkichi/charlie-work/issues/3449) |
| 10 | [3452](https://github.com/Senkichi/charlie-work/issues/3452) | retarget checkout patch sites and drop the worktree names from both Adapters | 12 | [3445](https://github.com/Senkichi/charlie-work/issues/3445), [3450](https://github.com/Senkichi/charlie-work/issues/3450), [3451](https://github.com/Senkichi/charlie-work/issues/3451) |
| 11 | [3453](https://github.com/Senkichi/charlie-work/issues/3453) | devin_shell reads its process start time outside the Popen try | 6 | [3445](https://github.com/Senkichi/charlie-work/issues/3445), [3452](https://github.com/Senkichi/charlie-work/issues/3452) |
| 12 | [3454](https://github.com/Senkichi/charlie-work/issues/3454) | extract adapter_launch.spawned.complete_launch and use it in both launch functions | 7 | [3453](https://github.com/Senkichi/charlie-work/issues/3453) |
| 13 | [3455](https://github.com/Senkichi/charlie-work/issues/3455) | devin_review_resume uses complete_launch for its post-spawn tail | 8 | [3454](https://github.com/Senkichi/charlie-work/issues/3454) |
| 14 | [3456](https://github.com/Senkichi/charlie-work/issues/3456) | launch_claude_worker honours writes_terminal_record before starting the watcher | 13 | [3454](https://github.com/Senkichi/charlie-work/issues/3454) |
| 15 | [3457](https://github.com/Senkichi/charlie-work/issues/3457) | extract sidecar_failure.record_sidecar_failure; the two old writers delegate to it | 10 | [3446](https://github.com/Senkichi/charlie-work/issues/3446), [3456](https://github.com/Senkichi/charlie-work/issues/3456) |
| 16 | [3460](https://github.com/Senkichi/charlie-work/issues/3460) | one late-bound record_failure factory and delete the two old writer names | 11 | [3457](https://github.com/Senkichi/charlie-work/issues/3457), [3459](https://github.com/Senkichi/charlie-work/issues/3459) |
| 17 | [3463](https://github.com/Senkichi/charlie-work/issues/3463) | add spawn_ops_for, retarget tail patch sites and delete devin_terminal_record.py | 14 | [3455](https://github.com/Senkichi/charlie-work/issues/3455), [3460](https://github.com/Senkichi/charlie-work/issues/3460), [3461](https://github.com/Senkichi/charlie-work/issues/3461), [3462](https://github.com/Senkichi/charlie-work/issues/3462) |
| 18 | [3464](https://github.com/Senkichi/charlie-work/issues/3464) | retire the per-Adapter checkout and writer test duplicates the matrices cover | 15 | [3460](https://github.com/Senkichi/charlie-work/issues/3460) |

Not filed:

- Dropped (from a decision): give test_sink_statuses_no_literal_pair.py a retired-module list so a deleted source module keeps its leaf. Folded into local-merge-gate-07, which covers both test files.
- Dropped (step 16): one launch_failed constructor, per-harness launch policy and launch request as a later design round. Not filed this round. ADP-Q10 sequences step 16 after the typed Reviewer launch request on host/launch.py (not yet designed), and ADP-Q11 drafts its ADR only when that round opens; it needs its own design, ADR and CLAUDE.md wording update.

## gh argv edge

Design: [`../2026-12-11-deepening-gh-argv-edge.md`](../2026-12-11-deepening-gh-argv-edge.md), section 9. Decisions: [`gh-argv-edge.md`](gh-argv-edge.md).

| Unit | Issue | What the PR does | Design step | Lands after |
|---|---|---|---|---|
| 01 | [3485](https://github.com/Senkichi/charlie-work/issues/3485) | add Workflow run and Edge client to CONTEXT.md |  |  |
| 02 | [3487](https://github.com/Senkichi/charlie-work/issues/3487) | pin the gh argv call-site census and the argv ci_fleet sends through the plain client | 1 |  |
| 03 | [3503](https://github.com/Senkichi/charlie-work/issues/3503) | pin the Workflow run command and read sites before WorkflowRuns lands | 1 |  |
| 04 | [3504](https://github.com/Senkichi/charlie-work/issues/3504) | pin the Listings, Lookups, discussion and doctor read behaviour | 1 |  |
| 05 | [3486](https://github.com/Senkichi/charlie-work/issues/3486) | rewrite the two vacuous class-level GitHub.run patch tests on make_github |  |  |
| 06 | [3505](https://github.com/Senkichi/charlie-work/issues/3505) | add a typed Request construction arm to the Janitor gate's external-API check |  |  |
| 07 | [3488](https://github.com/Senkichi/charlie-work/issues/3488) | delete the unused GraphQL argv row, reconcile._fetch_snapshot and Transport._run_bool | 2 | [3487](https://github.com/Senkichi/charlie-work/issues/3487) |
| 08 | [3489](https://github.com/Senkichi/charlie-work/issues/3489) | add the named-operation scaffolding: OpScript fake, conventions table and local_no_remote | 3 | [3487](https://github.com/Senkichi/charlie-work/issues/3487) |
| 09 | [3490](https://github.com/Senkichi/charlie-work/issues/3490) | add the read-only ci_fleet Edge client and the ci_fleet_client accessor | 7 | [3485](https://github.com/Senkichi/charlie-work/issues/3485), [3486](https://github.com/Senkichi/charlie-work/issues/3486), [3488](https://github.com/Senkichi/charlie-work/issues/3488), [3489](https://github.com/Senkichi/charlie-work/issues/3489) |
| 10 | [3491](https://github.com/Senkichi/charlie-work/issues/3491) | hand ci_fleet the Edge client at every read-only site and pin the hand-off census | 7 | [3490](https://github.com/Senkichi/charlie-work/issues/3490) |
| 11 | [3509](https://github.com/Senkichi/charlie-work/issues/3509) | add WorkflowRuns.workflow_run_command and delete the rerun and cancel ladders | 4 | [3491](https://github.com/Senkichi/charlie-work/issues/3491), [3503](https://github.com/Senkichi/charlie-work/issues/3503), [3505](https://github.com/Senkichi/charlie-work/issues/3505), [3508](https://github.com/Senkichi/charlie-work/issues/3508) |
| 12 | [3510](https://github.com/Senkichi/charlie-work/issues/3510) | add the WorkflowRuns reads and the pure plan_superseded_cancels | 5 | [3479](https://github.com/Senkichi/charlie-work/issues/3479), [3509](https://github.com/Senkichi/charlie-work/issues/3509) |
| 13 | [3511](https://github.com/Senkichi/charlie-work/issues/3511) | move main_ci_reclaim's Workflow run listing onto workflow_runs_on_branch | 6 | [3510](https://github.com/Senkichi/charlie-work/issues/3510) |
| 14 | [3513](https://github.com/Senkichi/charlie-work/issues/3513) | add Lookups.issue_blocked_by and route the native dependency fetch through it | 8 | [3504](https://github.com/Senkichi/charlie-work/issues/3504), [3511](https://github.com/Senkichi/charlie-work/issues/3511), [3512](https://github.com/Senkichi/charlie-work/issues/3512) |
| 15 | [3523](https://github.com/Senkichi/charlie-work/issues/3523) | add the three worktree Lookups reads and retype WorktreeCleanGH | 9 | [3512](https://github.com/Senkichi/charlie-work/issues/3512), [3513](https://github.com/Senkichi/charlie-work/issues/3513), [3522](https://github.com/Senkichi/charlie-work/issues/3522) |
| 16 | [3529](https://github.com/Senkichi/charlie-work/issues/3529) | add Listings for Reconcile's complete PR and issue reads | 10 | [3512](https://github.com/Senkichi/charlie-work/issues/3512), [3523](https://github.com/Senkichi/charlie-work/issues/3523), [3525](https://github.com/Senkichi/charlie-work/issues/3525), [3528](https://github.com/Senkichi/charlie-work/issues/3528) |
| 17 | [3530](https://github.com/Senkichi/charlie-work/issues/3530) | add Comments.pr_discussion and delete workflow._gh_api_list | 11 | [3512](https://github.com/Senkichi/charlie-work/issues/3512), [3529](https://github.com/Senkichi/charlie-work/issues/3529) |
| 18 | [3531](https://github.com/Senkichi/charlie-work/issues/3531) | add Diagnostics.auth_status and route doctor's gh auth row through it | 12 | [3480](https://github.com/Senkichi/charlie-work/issues/3480), [3512](https://github.com/Senkichi/charlie-work/issues/3512), [3530](https://github.com/Senkichi/charlie-work/issues/3530) |
| 19 | [3532](https://github.com/Senkichi/charlie-work/issues/3532) | rewrite doctor's field-list check over Diagnostics.field_list_report | 13 | [3512](https://github.com/Senkichi/charlie-work/issues/3512), [3531](https://github.com/Senkichi/charlie-work/issues/3531) |
| 20 | [3533](https://github.com/Senkichi/charlie-work/issues/3533) | retarget the tests that use gh.run only as a vehicle into the guard | 14 | [3512](https://github.com/Senkichi/charlie-work/issues/3512), [3532](https://github.com/Senkichi/charlie-work/issues/3532) |
| 21 | [3534](https://github.com/Senkichi/charlie-work/issues/3534) | delete GitHub.run, the argv table and the legacy shim | 15 | [3512](https://github.com/Senkichi/charlie-work/issues/3512), [3533](https://github.com/Senkichi/charlie-work/issues/3533) |
| gate | [3512](https://github.com/Senkichi/charlie-work/issues/3512) | go or no-go on converting the remaining gh.run callers and deleting the argv edge |  | [3504](https://github.com/Senkichi/charlie-work/issues/3504), [3505](https://github.com/Senkichi/charlie-work/issues/3505), [3511](https://github.com/Senkichi/charlie-work/issues/3511) |

Not filed:

- Already on `main` (from a decision): let the provisioning and scale-down hand-offs mint runner tokens through a provisioning-only client. Delivered by [3352](https://github.com/Senkichi/charlie-work/issues/3352).
- Already on `main` (from a decision): return a value from GitHub.run(allow_failure=True) when the repository slug cannot be resolved. Delivered by [3341](https://github.com/Senkichi/charlie-work/issues/3341).
- Already on `main` (from a decision): fail doctor's field-list rows when the probe-target lookup fails. Delivered by [3351](https://github.com/Senkichi/charlie-work/issues/3351).

## Review claim

Design: [`../2026-12-11-deepening-reviewer-claim.md`](../2026-12-11-deepening-reviewer-claim.md), section 9. Decisions: [`reviewer-claim.md`](reviewer-claim.md).

| Unit | Issue | What the PR does | Design step | Lands after |
|---|---|---|---|---|
| 01 | [3564](https://github.com/Senkichi/charlie-work/issues/3564) | add Review claim and Claimable to CONTEXT.md | 1 |  |
| 02 | [3565](https://github.com/Senkichi/charlie-work/issues/3565) | correct ADR-0009's quota consequence for the Local path |  |  |
| 03 | [3566](https://github.com/Senkichi/charlie-work/issues/3566) | pin every Review claim write site with characterization tests | 2 | [3564](https://github.com/Senkichi/charlie-work/issues/3564) |
| 04 | [3567](https://github.com/Senkichi/charlie-work/issues/3567) | add the PR path and Local path Reviewer dispatch parity table and claim ordering pins | 3 | [3564](https://github.com/Senkichi/charlie-work/issues/3564) |
| 06 | [3570](https://github.com/Senkichi/charlie-work/issues/3570) | move the Reviewer turn-cap helpers verbatim from workflow.py to review_turn_cap.py | 8 | [3566](https://github.com/Senkichi/charlie-work/issues/3566), [3567](https://github.com/Senkichi/charlie-work/issues/3567), [3569](https://github.com/Senkichi/charlie-work/issues/3569) |
| 07 | [3571](https://github.com/Senkichi/charlie-work/issues/3571) | create the review_claim package with the refund rule and a hard claim-field ownership guard | 4 | [3566](https://github.com/Senkichi/charlie-work/issues/3566), [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3570](https://github.com/Senkichi/charlie-work/issues/3570) |
| 08 | [3575](https://github.com/Senkichi/charlie-work/issues/3575) | add claimable, reap_view and cap_reached and route both cap Escalations through cap_reached | 5, 14 | [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3571](https://github.com/Senkichi/charlie-work/issues/3571), [3574](https://github.com/Senkichi/charlie-work/issues/3574) |
| 09 | [3576](https://github.com/Senkichi/charlie-work/issues/3576) | route the stalled-review sweep and provider outage claim writes through step and reap_view | 6 | [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3575](https://github.com/Senkichi/charlie-work/issues/3575) |
| 10 | [3577](https://github.com/Senkichi/charlie-work/issues/3577) | route Verdict, Review packet and Verdict-miss claim writes through step | 7 | [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3576](https://github.com/Senkichi/charlie-work/issues/3576) |
| 11 | [3578](https://github.com/Senkichi/charlie-work/issues/3578) | add the Reviewer dispatch apply shell, adopt it on the Local path, and record the ADR | 9 | [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3570](https://github.com/Senkichi/charlie-work/issues/3570), [3577](https://github.com/Senkichi/charlie-work/issues/3577) |
| 12 | [3579](https://github.com/Senkichi/charlie-work/issues/3579) | make dispatch_reviews claim, launch and settle Reviewers through the apply shell | 10 | [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3578](https://github.com/Senkichi/charlie-work/issues/3578) |
| 13 | [3580](https://github.com/Senkichi/charlie-work/issues/3580) | let the Local path reclaim stale and orphaned Review claims | 11 | [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3575](https://github.com/Senkichi/charlie-work/issues/3575), [3578](https://github.com/Senkichi/charlie-work/issues/3578) |
| 14 | [3581](https://github.com/Senkichi/charlie-work/issues/3581) | let the Local path claim a failed Review claim that has no failed_at | 12 | [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3580](https://github.com/Senkichi/charlie-work/issues/3580) |
| 15 | [3582](https://github.com/Senkichi/charlie-work/issues/3582) | select Local Review candidates through the shared review dispatch selection | 13 | [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3581](https://github.com/Senkichi/charlie-work/issues/3581) |
| 16 | [3583](https://github.com/Senkichi/charlie-work/issues/3583) | close out the Review claim migration with the final ownership allowlist and docstrings | 18 | [3569](https://github.com/Senkichi/charlie-work/issues/3569), [3579](https://github.com/Senkichi/charlie-work/issues/3579), [3582](https://github.com/Senkichi/charlie-work/issues/3582) |
| gate | [3569](https://github.com/Senkichi/charlie-work/issues/3569) | go or no-go on the Review claim refactor once the parity table is in |  | [3566](https://github.com/Senkichi/charlie-work/issues/3566), [3567](https://github.com/Senkichi/charlie-work/issues/3567) |

Not filed:

- Dropped (from a decision): decide #2089 item 1 and optionally emit review_quota_exhausted on a Local quota hit. Folded into the reviewer-claim gate issue as a question for the Operator (keep LEDGER_ONLY; an additive Local review_quota_exhausted Event only if the Operator asks for it).
- Already on `main` (step 14): Local turn-limit backstop blocks and escalates at max_consecutive_turn_limit_misses. Delivered by [3361](https://github.com/Senkichi/charlie-work/issues/3361).
- Already on `main` (step 15): Local path honours max_local_review_processes. Delivered by [3362](https://github.com/Senkichi/charlie-work/issues/3362).
- Dropped (step 16): Local cap Escalation preconditions match the PR path. RC-Q4 option (b): step 16 declined; it changes Escalation semantics with no defect behind it. The difference stays declared in the parity table (rc-04).
- Dropped (step 17): Local review_dispatch Event payloads converge on the PR shape. RC-Q4 option (b) and RC-D2: step 17 as written (remove DispatchEventShape.LOCAL, emit every pass) is declined; replaced by additive launched/failed/quota_hit keys with today's cadence, issue 3363 (open; PR 3421 waits on human sign-off for raising the local_lanes.py mark from 1600 to 1800).
