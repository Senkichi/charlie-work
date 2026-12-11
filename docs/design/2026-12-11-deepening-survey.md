# Architecture deepening survey, December 2026: index

## 1. Status

Approved by the Operator on 2026-12-11, as amended by the
[decision register](2026-12-11-deepening-decisions/README.md). This survey changed
no source, test or config file. The defects it found are filed and fixed, and each
design's migration plan is filed as Worker-sized issues, listed in
[the step list](2026-12-11-deepening-decisions/steps.md).

This is a follow-on to the September to October deepening program (waves A to
D: Worker fate, the dead-worker sweep, config validation in ADR-0007, the merge
path, the GitHub transport in ADR-0006, and the Host ports).

## 2. Method

- **Survey.** Ten subsystem areas, one explorer and one skeptic per area. The
  explorer named candidates where a module's interface is nearly as wide as its
  implementation, or where the same knowledge is written out at several call
  sites. The skeptic opened the cited code and tried to refute each one.
  Result: 48 candidates, none refuted outright, 34 confirmed with corrections,
  14 talked down, and 12 more added by the skeptics.
- **Design round.** For each of the top eight: three independent designs under
  different constraints (smallest interface, cheapest safe migration, and the
  house gather / decide / apply shape), then a critique of all three against
  the real call sites, then one recommended design.
- **Fact check.** Each finished doc was then read against the code by two
  independent checkers, one per half. They opened the code for 918 claims
  across the eight docs and reported 59 problems: 39 imprecise (a line range
  or count off without changing the argument), 11 wrong, and 9 where a
  migration step as written could not have worked (a test or reader the step
  forgot, a constant it deleted while still in use). All were confirmed and
  corrected in the docs. See section 7 for what that pass does not cover.

Terms: a module is *deep* when it puts a lot of behaviour behind a small
interface. The *deletion test* asks whether deleting the module would make its
complexity vanish (it was a pass-through) or reappear in every caller (it was
earning its keep). A seam with one implementation is hypothetical; with two it
is real.

## 3. The eight designs

Ranked by value against risk, as the survey left them.

| # | Candidate | Doc | Steps | Winning lens |
|---|-----------|-----|-------|--------------|
| 1 | Reviewer claim lifecycle shared by the PR path and the Local path | [reviewer-claim](2026-12-11-deepening-reviewer-claim.md) | 18 | migration |
| 2 | Local merge gate as one package with a typed claim | [local-merge-gate](2026-12-11-deepening-local-merge-gate.md) | 12 | minimal |
| 3 | Fleet registry hands out typed registered repos; a Lane opener | [fleet-registry-lane](2026-12-11-deepening-fleet-registry-lane.md) | 15 | migration |
| 4 | Rework launch decision per PR; Restart intensity cap stated once | [rework-launch-decision](2026-12-11-deepening-rework-launch-decision.md) | 12 | migration |
| 5 | Reconcile detection made read-only; its private dead-worker copy retired | [reconcile-readonly](2026-12-11-deepening-reconcile-readonly.md) | 13 | migration |
| 6 | Git probes with three-valued answers | [git-probes](2026-12-11-deepening-git-probes.md) | 20 | migration |
| 7 | Shared Adapter launch phases | [adapter-launch-phases](2026-12-11-deepening-adapter-launch-phases.md) | 16 | migration |
| 8 | Retire the legacy gh-argv edge (`GitHubLike.run`) | [gh-argv-edge](2026-12-11-deepening-gh-argv-edge.md) | 15 | minimal |

Every plan starts with characterization tests that pin today's behaviour and
change no source. Every intended behaviour change is its own named step, so the
operator can decline one without unpicking the rest.

The 126 decisions these designs leave open, each with options, a recommendation
and the reasoning, are in the
[decision register](2026-12-11-deepening-decisions/README.md). It also lists the
defect issues filed and the choices already decided.

## 4. Defects found along the way

These came out of reading the code for the designs. Each is described in the
linked doc with its evidence. None has been fixed.

- **Reconcile kills from inside detection.** `detect_drift` kills a
  launch-stalled live Worker and reaps Sidecars with neither `fix` nor
  `dry_run` consulted, so a plain `charlie mop-up`, a `--dry-run` mop-up and
  the periodic Reconcile under a dry-run Repo pass all mutate the host. This
  one was reproduced with a scratch probe, not only read. See
  [reconcile-readonly](2026-12-11-deepening-reconcile-readonly.md).
- **Reconcile defers itself.** A state re-read under the non-reentrant state
  lock makes one Reconcile path wait out its own lock. Same doc, fixed first in
  its plan.
- **Local merge gate relaunch bounds never trip on alternating failures.** The
  orphan relaunch drops the resync count and the resync relaunch drops the
  orphan count, and both default to zero. Confirmed by reading; no failing test
  exists yet. See [local-merge-gate](2026-12-11-deepening-local-merge-gate.md).
- **A failed git probe reads as "no".** Several ancestry and count probes turn
  could-not-determine into a negative answer. One instance, a fail-open in the
  worktree reset guard, was reproduced on a real temporary repository. See
  [git-probes](2026-12-11-deepening-git-probes.md).
- **The Restart intensity cap has no single statement.** It is compared at 15
  places in six files, with `>=` before an attempt and `>` after one, and with
  different precedence at dispatch and in the dead-worker sweep. See
  [rework-launch-decision](2026-12-11-deepening-rework-launch-decision.md).

## 5. Cheap moves outside the eight

- **Config import reach.** Importing `charlie_work.config` executes about 100
  modules because `config.py` imports the GitHub client for one frozenset and
  reaches `github_capabilities.circuit_breaker` for one dataclass. Moving those
  two definitions drops the runtime reach to about 40 and cuts the GitHub
  client, capabilities, transport and API budget out of it.
- **Tolerant JSON read.** `atomic_write` owns the write half only. Each Sidecar
  reader re-implements the tolerant read, and the copies disagree on what a
  torn or missing file means.

Confirmed but larger and riskier than the eight, left for a later round: the
Janitor gate route ladder inside `review()`, a state.json transaction helper
(about 211 lock blocks in 70 files), and Stranded work publication (two full
copies of the push, PR-create and label protocol).

Added when the decisions were taken: retiring the gh-shaped `GitHubRunResult`
(its `to_run_result`, `expect_ok` and `expect_json` rendering and synthetic
return codes; 23 `isinstance` checks in 12 modules outside
`github_capabilities`) is a separate candidate. The gh-argv design keeps it as
the value convention for its new operations.

## 6. What the survey talked down

Recorded so the next survey does not re-propose them without new evidence.

- A global orchestration context object to replace `self` plus the reach-back
  through the workflow module. Each candidate should bring its own small ports
  value instead.
- One detector per drift kind in Reconcile.
- Splitting `worktree.py` by concept.
- A review subject seam.
- A CI gate command shell.
- "Steps as data" for the Repo pass.
- Collapsing the two Reviewer reap sweeps into one.
- A git Host port with a fake. Real temporary repositories are the better
  substitute; this is why the git probes design is a typed-operation layer.

On the earlier program: the merge path, the orphan and stalled sweeps and the
Worker fate resolver stayed deep. Moving `OrchestratorApp` method bodies into
`orchestration/` did not produce depth. About 190 functions in 61 modules still
share `self` and about 150 names reached back through the workflow module.

## 7. Caveats

- The fact check compares statements about today's code against the code. It
  does not prove a design is right, and it does not run the migration. Nine
  plan-breaking errors in about 120 steps is a rate, not a floor: expect each
  step's first Worker to find more.
- The checkers did not re-run the scratch probes the docs describe, did not
  check issue status on GitHub, and left projections alone (line counts after
  a step, ratchet marks after a move).
- Value and risk rankings are judgments from reading, not measurements.
- Claims about the installed `ci_fleet` package (in the gh-argv doc) were read
  from the installed copy in the development environment, not from this repo.
- Two of the defects in section 4 were reproduced by running code; the rest
  were confirmed by reading only.
- Each doc ends with open questions that are the operator's to decide. Several
  designs touch a decision record (ADR-0002 for the gh-argv edge, a proposed
  ADR-0011 for git probes) and say so. New ADR numbers 0011 to 0016 were
  assigned across the designs when the steps were filed, so parallel pull
  requests do not collide; the step list says which issue carries which.
