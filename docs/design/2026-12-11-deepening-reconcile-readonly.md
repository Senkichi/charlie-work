# Reconcile Detection Made Read-Only, With One Owner for Worker Death: Design

## 1. Status

**Status:** Approved by the Operator on 2026-12-11, as amended by the [decision register](2026-12-11-deepening-decisions/reconcile-readonly.md). Where this document and the register differ, the register wins. The migration plan is filed as issues: see [the step list](2026-12-11-deepening-decisions/steps.md#read-only-reconcile), which also says which steps an earlier defect fix already delivered, which were dropped and which sit behind a gate. Steps 3 and 4 landed as defect fixes; steps 12 and 13 are dropped; step 7 sits behind a soak and host-config gate; the ADR is number 0016.

## 2. Problem

Reconcile finds and repairs drift between the lifecycle state and what really happened on GitHub. It lives in `src/charlie_work/reconcile.py` (3480 lines, file-size mark 3600). The operator runs it as `charlie mop-up [--fix]`; every Repo pass also runs it with `fix=True` when the 30 minute interval is due (`config.py:889`, `orchestration/state_pr_capability_lanes.py:317-321`). Six things are wrong, in descending order of urgency.

**2.1 Detection mutates the host, and the read-only command reaches that code.** Confirmed by reading the chain and by a scratch probe.

- `cli.py:1530-1531` calls `app.reconcile(fix=args.fix)`. `reconcile()` takes `supervisor.lock` only `if fix and not dry_run` (`orchestration/misc_reconcile.py:69`), then `_reconcile_locked` calls `detect_drift(..., repo_root=self.repo_root, ...)` unconditionally (`misc_reconcile.py:146-154`), ahead of the `fix and not dry_run and drift` gate at `:165`.
- `detect_drift` (`reconcile.py:1177-1186`) has no `fix` or `dry_run` parameter. The Worker block is gated only by the GraphQL budget check (`:1224-1227`), `repo_root is not None` (`:1685`) and `sessions_dir.is_dir()` (`:1702`).
- Launch-stall block (`:1710-1739`): for a Worker with `w.error is None and w.is_alive()` whose log satisfies `_log_is_stalled_at_shim` under `watchdog.launch_stall_grace_minutes`, it records a failure (`:1723`), calls `kill_process_tree` (`:1732`, imported directly from `process_utils` at `:64`, not through the write gate) and reaps the Sidecar (`:1735`).
- Confirmed-dead block (`:1783-1899`): one more gate, `not skip_dead_session_sweep`. It persists the inconclusive-probe counter (`:1786-1791`), runs `classify_and_record` (`:1833`, `:1835`), records a failure (`:1822`, `:1840`) and reaps the Sidecar (`:1895`).

So plain `charlie mop-up`, `charlie --dry-run mop-up` with or without `--fix`, and the periodic Reconcile under a dry-run Repo pass all reach the kill; the first two hold no supervisor lock. The periodic caller passes `skip_dead_session_sweep=True`, which skips only the confirmed-dead block. The probe drove `app.reconcile` three ways (`fix=False`; `fix=False` on a dry-run app; `fix=True` on a dry-run app) against a live Worker frozen at the shim marker: each run killed once and unlinked the Sidecar, and none wrote a label. The `--fix` help text says that without the flag "reconcile is strictly read-only" (`cli.py:241-242`). That is false today.

**2.2 A live lock defect hides one repair.** Confirmed by a scratch probe (lock timeout lowered to 2 s) and by reading. `_mergequeue_requeue_capped` calls `load_state_locked` (`reconcile.py:543`) while `_reconcile_locked` already holds the non-reentrant state lock (`misc_reconcile.py:115`). Its `except` list (`:550`) does not include `StateLockBusy`, so the whole Reconcile waits out the 30 s lock timeout (`state.py:61`) and returns "reconcile deferred: state lock held". Trigger: an OPEN PR labelled `blocked`, Aviator check failed with every other check green, approved at head, a merge-queue label configured and absent from the PR, requeue cap above 0 (`:649-654`). One such PR defers every Reconcile pass on that repo, and the `aviator_stale_blocked` re-add has never run under the lock.

**2.3 Reconcile carries a second, weaker copy of the dead-Worker disposition.** `reconcile.py:1901-2022` decides escalate, Salvage or return to Ready, with five drift kinds, five `apply_fixes` arms (`:3316-3453`) and `reconcile_salvage.py` (294 lines). It has no Restart intensity cap, no cross-repo scope check and no Park path. Because the periodic caller skips it, the copy runs only under `mop-up`. The flag exists because a second scan would halve the dead-Worker grace period; the docstring explaining it (`:1205-1208`) is stale, since the block now goes through `is_worker_confirmed_dead` (`:1786`). `mop-up --fix` with drift still runs detection twice (`misc_reconcile.py:147`, `:180`), so that counter advances twice per command (confirmed by reading).

**2.4 The launch-stall Tripwire is owned by a detector.** `_log_is_stalled_at_shim` (`worker.py:70`) has one caller, `reconcile.py:1714`. The grace is 5 minutes (`config.py:2111`) but the check samples only at the Reconcile interval, and not at all when `reconcile_pass.enabled` is off (`config.py:882`). The stalled sweep, which runs every Repo pass (`orchestration/reap_loop.py:115`) and already owns kill, failure record and event, knows nothing about the shim marker.

**2.5 The same snapshot is fetched four times.** `_fetch_prs` is called at `reconcile.py:590`, `:829`, `:994` and `:1256`; `_reconcile_locked` sums the four detectors and repeats the sum after applying (`misc_reconcile.py:146-162`, `:179-197`), so a fixing pass walks the PR list eight times under the state lock. A PR carrying both `blocked` and the merge-queue label has its check runs read twice (`:603`, `:1014`). The detectors stay separate only to protect `detect_drift`'s "two list queries" contract (`:565-573`), and `:772-775` already calls one shared fetch "a legitimate follow-up".

**2.6 No unit smaller than the whole function.** `detect_drift` is 1541 lines: three passes coupled by shared mutable locals whose fill order is load-bearing (`:1297-1353`, and the comment at `:1682-1684`). `DriftItem` has 17 fields (`:93-140`), eight of them used only by the Worker kinds. `apply_fixes` (`:2720-3480`) has 20 arms, rebuilds the frozen item 10 times to append an outcome note, and carries six `write-gate-exempt(issue=2226)` comments. Two `snapshot_truncated` blocks (`:2661`, `:2692`) are guarded by flags that are never reassigned (`:1271`, `:1294`). The injected `now` is overwritten at `:1711`, and the clock is read directly at `:978`, `:1228`, `:1711`, `:1833`, `:1835` and `:3349`.

Counts that matter: 25 drift kinds (20 after this design), 244 tests in 14 reconcile test files, 46 direct test calls to the three merge-queue detectors, and a write-gate baseline of 3 for `reconcile.py` plus 3 for `reconcile_salvage.py`.

## 3. What already exists

- **The dead-worker sweep** (`dead_worker_sweep/dead_sessions.py`, entry `classify_dead_sessions` at `:517`; the code still says "dead-session"). Its docstring states it is self-sufficient when called alone (`persist_inconclusive_probe_counter` defaults to True). It takes a `WriteGate`, takes the state lock itself (`:196`, `:266`), and is not dry-run safe: `record_failure` (`:313`, `:470`) and `classify_and_record` (`:458`) are direct calls. It starts with an unguarded `gh.pr_list()` (`:123` via `:537`). Callers reach it through the `charlie_work.workflow` alias (`workflow.py:556`), for example `pass_deadline.py:387` and `repo_retirement.py:224`.
- **The stalled sweep** (`dead_worker_sweep/decide_stalled.py`, `stalled_model.py`, `apply_stalled.py`): a replayed decision table whose shell kills through `write_gate.kill_process_tree` (`apply_stalled.py:142`) and returns early when `watchdog.enabled` is off (`:397`). It never reaps a Sidecar.
- **A Host port for the one Worker fact Reconcile must keep:** `host.current().sessions.live_issue_numbers(sessions_dir)` (`host/sessions.py:30`, `:67-70`).
- **Failure stamps are write-once:** both classification writers skip an already-classified Sidecar (`claude_code.py:1732-1734`, `devin_failure_classification.py:208-210`).
- **Guards to reuse:** the AST test that every `apply_fixes` call site is dominated by `not dry_run` (`tests/test_reconcile_apply_fixes_dry_run_gate.py:32`); the reconcile-only `FakeGitHub` (`tests/_reconcile_fixtures.py:43`), which can fail label writes but has no `pr_list` or `issue_list`.
- **Exemplars:** `merge_path/` (gather, pure decide over frozen facts, apply shell), the stalled sweep's three files as a size reference, `main_sync` with its read snapshot, `worker_fate.resolve_fate`, `host/` with Real and Fake.
- **Closed issues that bound this work:** #2111 gave the dead-worker sweep its staged plans on purpose; #2226 declared `apply_fixes` "out-of-wave raw territory"; #2233 routed clock reads through the Host port but did not cover `reconcile.py`; #343 and #755 made `is_worker_confirmed_dead` the single enforcement point; #1229 added the branch-issue validator; #1969 made Reconcile run unattended.

## 4. Goals and non-goals

**Goals**

- `detect_drift` and everything it calls performs no kill, no Sidecar write and no reap, by construction and not by a flag. A report, a dry run and the verify round are safe without a lock.
- A dead Worker has one owner (the dead-worker sweep) and the launch-stall Tripwire has one owner (the stalled sweep, inside the Supervisor).
- One PR list walk and one issue list walk per detection round.
- The three passes and the repair table become named units with explicit hand-offs, with the item order unchanged.
- Every step is one Worker's PR, leaves the tree green, and states its behaviour change.

**Non-goals**

- One detector per drift kind, typed per-kind drift values, or an enum for `kind`.
- Reshaping the dead-worker sweep. Its staged plans stay as they are.
- Moving `apply_fixes` onto the write gate, or pure planners for repairs. Both are possible follow-ups (section 9, "Later").
- A preview of what the dead-worker sweep would do. Read-only `mop-up` loses that preview.
- Changing `detect_mergequeue_wedged`'s fail-open branch validator (section 12).

## 5. Designs considered

**Minimal interface.** Fold the three merge-queue detectors into `detect_drift` so Reconcile has two entry points and a 9-field `DriftItem`, with the passes moved to six private modules at the package root. It has the smallest caller surface, and the only correct launch-stall gate (alive and error-free). Not chosen as the base: the fold rewrites 46 test call sites and every exact-list assertion on `detect_drift`, it spreads test-leaf removals over several PRs without naming the collect-only gate, and it hides the 2.2 lock fix inside a step declared "no change".

**Migration first (chosen as the base).** Keep `reconcile.py` as the one module and every signature; remove the host effects in strangler order (interim guard, Tripwire move, sweep call, deletion), then add one snapshot, three passes and a handler table in place. It is the only design that isolates the lock defect, confines test-leaf removal to one PR and guards the sweep call with an explicit `not dry_run`. Its weakness is depth: one module of about 2900 lines and a permanent optional `snapshot` keyword on four functions. Its launch-stall row also needed a stricter gate and a different position, both fixed below.

**House style.** A `reconcile_drift/` package: gather into a frozen snapshot, pure decide functions per pass, pure `plan_fix` planners returning steps, an executor on the write gate. It has the best end state and test surface. Not chosen as the base: about nine PRs rename test leaves, its `apply_fixes` builds a live `WriteGate` when none is passed (which `require_write_gate` forbids, `write_gate.py:264-281`), two behaviour changes sit in a step labelled "no decision changes", and its launch-stall row is unreachable as drawn. Its pure pass tests and planner are kept as optional follow-ups.

A fourth shape, one detector per kind with a precedence table, was ruled out in scoping: the relative order of 40-odd issue-numbered fixes is the behaviour, and a table of 25 small detectors would move that knowledge without reducing it.

## 6. Recommended design

**Placement.** Nothing new is a module. Detection, the snapshot, the three passes and the handler table stay in `src/charlie_work/reconcile.py`, which only shrinks (about 2900 lines at the end). The launch-stall row goes into the existing three stalled-sweep files. The one wiring change is inline in the existing `reconcile()` in `orchestration/misc_reconcile.py`; no top-level `def` is added there, because each one is installed as an `OrchestratorApp` method. `reconcile_salvage.py` is deleted. Staying in place keeps the 27 test files that import from `charlie_work.reconcile` and the attribute patch on `reconcile._pr_review_approved_at_head` (`tests/test_reconcile_mergequeue.py:528`) working untouched.

**Caller-visible interface (end state).**

```python
# src/charlie_work/reconcile.py
@dataclass(frozen=True)
class DriftItem:                               # 17 fields today, 9 at the end
    kind: str                                  # wire value: reconcile event payload["kind"]
    issue_number: int | None
    pr_number: int | None
    detail: str
    fix_actions: tuple[str, ...]
    remove_labels: tuple[str, ...] = ()
    add_labels: tuple[str, ...] = ()
    new_status: str | None = None
    mergequeue_revoked_reason: str | None = None   # ADR-0003, read cross-pass by merge_ready

REPORT_ONLY_KINDS: frozenset[str]              # {"terminal_state_stale", "snapshot_truncated"}

@dataclass(frozen=True)
class DriftSnapshot:
    prs: tuple[dict[str, Any], ...]            # fetched, every state; no synthesized Local path records
    issues: tuple[dict[str, Any], ...]
    live_worker_issues: frozenset[int]         # Host port read; empty when repo_root is None
    now: datetime                              # the round's single clock sample

def gather_drift_snapshot(gh, config, *, repo_root: Path | None = None,
                          now: datetime | None = None) -> DriftSnapshot: ...
def detect_all_drift(gh, state, config, *, repo_root: Path | None = None,
                     state_path: Path | None = None, now: datetime | None = None) -> list[DriftItem]: ...

# Existing entry points keep their shape; `snapshot=None` means "gather as today".
def detect_drift(gh, state, config, *, repo_root=None, state_path=None, now=None,
                 snapshot: DriftSnapshot | None = None) -> list[DriftItem]: ...
def detect_aviator_stale_blocked(gh, config, *, repo_root=None, state: dict | None = None,
                                 snapshot: DriftSnapshot | None = None) -> list[DriftItem]: ...
def detect_mergequeue_not_approved(gh, config, *, repo_root=None, snapshot=None) -> list[DriftItem]: ...
def detect_mergequeue_wedged(gh, config, state, *, repo_root=None, snapshot=None) -> list[DriftItem]: ...

@dataclass(frozen=True)
class PrPassResult:
    items: tuple[DriftItem, ...]               # PR pass kinds, then state_pr_missing_on_github
    prs_linking_issue: Mapping[int, tuple[dict[str, Any], ...]]   # any state, any owner
    open_prs_by_issue: Mapping[int, tuple[dict[str, Any], ...]]   # OPEN and fleet-owned
    pr_numbers_on_github: frozenset[int]

@dataclass(frozen=True)
class IssuePassResult:
    items: tuple[DriftItem, ...]
    status_repaired: frozenset[int]            # suppresses issue_status_normalized in the next pass

@dataclass(frozen=True)
class StateEntryPassResult:
    items: tuple[DriftItem, ...]
    normalization_deferred: Mapping[int, tuple[int, ...]]         # detect_drift logs the warning

def pr_pass(snapshot, state, config) -> PrPassResult: ...
def issue_pass(snapshot, state, config, prs: PrPassResult, *, state_path=None) -> IssuePassResult: ...
def state_entry_pass(snapshot, state, config, prs: PrPassResult,
                     issues: IssuePassResult) -> StateEntryPassResult: ...

def apply_fixes(gh, state, drift: list[DriftItem], config, *, repo_root: Path | None = None,
                state_path: Path | None = None) -> dict[str, Any]: ...   # signature unchanged

# OrchestratorApp (orchestration/misc_reconcile.py)
def reconcile(self, *, fix: bool = False, dry_run: bool | None = None) -> CommandResult: ...
def _reconcile_locked(self, *, fix: bool = False, dry_run: bool = False) -> CommandResult: ...

# dead_worker_sweep/stalled_model.py: two defaulted fields, no new request type
@dataclass(frozen=True)
class HealthProbe:
    probe: Any
    health: Any
    next_inconclusive_count: int
    launch_stalled: bool = False               # alive, error-free, frozen at the shim marker

@dataclass(frozen=True)
class RecordFailure:
    issue: int
    fallback_kind: str = "stalled"             # "launch_stalled" for the new row
```

Contract of `detect_all_drift` and the four detectors: no GitHub mutation, no signal to any process, no Sidecar, State cache or event write; one PR list walk and one issue list walk per `detect_all_drift` call; check runs read only for OPEN PRs labelled `blocked`; `GraphQLBudgetError` and `GitHubError` raised as today, never degraded to an empty snapshot; items in today's order (PR pass, issue pass, state-entry pass, stale-blocked, not-approved, wedged).

**The launch-stall row.** `apply_stalled._serve(ProbeHealth)` sets `launch_stalled` to `w.error is None and w.is_alive() and worker._log_is_stalled_at_shim(...)` with the probe it already built, which is exactly today's gate at `reconcile.py:1710`. A weaker "not DEAD" gate would stamp a normally exited Worker whose real activity is between 5 and 20 minutes old. In `stalled_flow` three lines change: the stored-defer check (`decide_stalled.py:229`) also spares a launch-stalled Worker; the early return at `:232` becomes "neither STALLED nor DEAD, and not launch-stalled"; the rate-limit probe and release rows (`:237-262`) stay STALLED-only, so the new row sits after them. `_reap_flow` takes the fallback kind and emits `session_stalled` for anything not DEAD (`:177` today tests for STALLED only). `_serve(RecordFailure)` passes `request.fallback_kind`, replacing the literal at `apply_stalled.py:162`.

**Hand-off after the kill.** The stalled sweep does not reap. The killed Worker enters the state every crashed Worker already passes through: not alive, real activity fresh within `watchdog.stall_minutes` (20, `config.py:2089`). The dead-worker sweep reclaims it once that activity ages out (`worker.py:651`), at most about 15 minutes after the kill with default settings, and the `launch_stalled` stamp survives because stamps are write-once. Today the kill itself waits for the Reconcile tick, 15 minutes at the median, so time to Ready does not get worse; but kill and relabel no longer happen in one call. Section 12 asks whether to shorten it.

**Hidden behind the interface.** That there are four detectors and a fixed concatenation order; how many reads a round costs; that synthesized Local path records exist only inside `pr_pass` and can never reach the merge-queue detectors; the handler table, which kinds are report-only, the one label-repair helper and how a failed write is noted in the event; the Reviewer-alive deferral; and everything about Sidecars, post-mortems, probe counters, throttle windows and Salvage, none of which Reconcile can reach any more.

**Call site 1, `misc_reconcile.py:146` (before: two hand-written four-detector sums).**

```python
drift = detect_all_drift(self.gh, state, self.config,
                         repo_root=self.repo_root, state_path=self.paths.state_file)
fixed = False
post_fix_drift: list[DriftItem] = []
if fix and not dry_run and drift:
    new_state = apply_drift_fixes(self.gh, state, drift, self.config,
                                  repo_root=self.repo_root, state_path=self.paths.state_file)
    _wf.save_state(self.paths.state_file, new_state)
    # verify against GitHub as it is now: a second gather, on purpose
    post_fix_drift = detect_all_drift(self.gh, new_state, self.config,
                                      repo_root=self.repo_root, state_path=self.paths.state_file)
    fixed = len(post_fix_drift) == 0
elif fix and dry_run and drift:
    post_fix_drift = drift
```

**Call site 2, `misc_reconcile.py:79` (before: delegate to `_reconcile_locked` with the skip flag).**

```python
try:
    reaped: list[dict[str, Any]] | None = None
    if fix and not dry_run and iter_workers(self._layout.sessions_dir):
        # Before _reconcile_locked: the sweep takes the non-reentrant state lock itself.
        try:
            reaped = _wf._classify_dead_sessions_and_update_throttle_state(
                self._layout.sessions_dir, self.paths.state_file, self.gh, self.config,
                write_gate=self.write_gate, fleet_dir_override=self.fleet_dir_override)
        except StateLockBusy:
            return _wf._state_lock_busy_result("reconcile deferred: state lock held")
    result = self._reconcile_locked(fix=fix, dry_run=dry_run)
    if reaped is None:
        return result
    return replace(result, data={**result.data, "dead_workers_reaped": reaped})
finally:
    if supervisor_lock is not None:
        supervisor_lock.release()
```

The explicit `not dry_run` is deliberate (the sweep is not dry-run safe) and the AST gate is widened to enforce it. The "any Sidecar" test skips the sweep's unconditional `gh.pr_list()` when there is nothing to sweep. `dead_workers_reaped` is present only when the sweep ran. The periodic caller shrinks to `self._reconcile_locked(fix=True, dry_run=self.dry_run)`.

## 7. Dependency strategy

- **State cache:** passed in as facts. `_reconcile_locked` loads it under the state lock and hands the dict down; `apply_fixes` returns a new dict and the shell saves it through the existing atomic `save_state`. The requeue-cap check reads the dict in hand, never the file.
- **GitHub:** the existing `GitHubLike` seam, which already has two test implementations. List reads become snapshot facts; `commit_check_runs` stays a direct label-gated read; writes stay inside `apply_fixes` behind the caller's `fix and not dry_run`. No new transport (ADR-0006).
- **Processes:** Reconcile reads liveness only through the sessions Host port, whose Real resolves through `worker_fate.is_alive`, so the suite's patches on that name keep intercepting. The only kill is the stalled sweep's, through the write gate. Reviewer liveness in `apply_fixes` is unchanged.
- **git:** Reconcile's only remaining git effect is `remove_review_checkout` in the merged and closed PR handlers. Salvage exists only in the dead-worker sweep.
- **Clock:** one sample per round, carried as `DriftSnapshot.now`, defaulting to `host.current().clock.now()`.
- **Filesystem:** review-decision files and the `events.db` age fallback are read in process as today.
- **Events:** unchanged primitives and no new event kind. `apply_fixes` keeps `append_event(..., state_path=...)` (dual write); the launch-stall row reuses `session_stalled` with `failure_kind=launch_stalled`.

## 8. Testing

**Characterization first (steps 1 and 2, tests only).**

- `tests/test_reconcile_host_effects.py`: through `app.reconcile` with real Sidecars. Desired invariants as strict xfail: zero kills and an untouched Sidecar for read-only and dry-run runs, and the inconclusive-probe counter advanced at most once per `mop-up --fix`. All fail today; step 4 removes the markers.
- `tests/test_reconcile_round_golden.py`: one composite fixture with `repo_root` set and no Sidecar directory, driven at function level (no state lock held): a MERGED, a CLOSED and an OPEN PR, an un-owned PR, a queue-bot PR, a `blocked` PR, a merge-queue PR, issues for each label kind, state entries for each state-entry kind. It pins the ordered `(kind, issue, pr, remove, add, new_status)` list, then the State cache, label writes and ordered `reconcile` event payloads after `apply_fixes`, including one forced label failure, one live-Reviewer deferral (no event) and a wedged item (the `_escalate_issue` aliasing at `reconcile.py:3166`). Build it from existing per-kind tests.
- Read-count pin through `app.reconcile(fix=True)`: eight PR list walks today. Its `blocked` PR has no approved review decision, so the short-circuit at `reconcile.py:652-653` never reaches the 2.2 lock read.
- `tests/test_dws_dead_worker_parity.py`: for the fixtures behind Reconcile's escalate, Salvage, return-to-Ready and open-PR cases, run `classify_dead_sessions` and assert labels, State cache and events, with each known difference written as an expectation (Restart intensity cap, scope check, Park, the sweep's event kinds and throttle source). This is the decision record for retiring the copy.

**At the new interface.**

- Stalled decision table (`tests/test_dws_stalled_decision.py`): HEALTHY plus `launch_stalled` yields `KillTree`, `KillOrphans`, `RecordFailure(issue, "launch_stalled")` and one `session_stalled` event; DEAD ignores the flag; a stored defer window spares the Worker; dry run withholds `RecordFailure`; over-budget wins. Existing rows are untouched because both new fields are defaulted.
- A shell test in a new sibling file (`tests/test_worker_stalled_sessions.py` is at 768 lines): a not-alive Worker is never `launch_stalled`; a dry-run gate kills nothing; `watchdog.enabled` off does nothing; the dead-worker sweep later reclaims the Worker with the stamp intact.
- Wiring (`tests/test_charlie_work_reconcile.py`): `reconcile(fix=True)` calls the workflow alias exactly once, before detection, under the supervisor lock; never for read-only, dry-run, a held lock or an empty Sidecar directory; `StateLockBusy` maps to the busy result; `_maybe_reconcile_drift` never calls it.
- Snapshot: one PR walk and one issue walk per `detect_all_drift`; detectors given a snapshot make zero list calls; check runs only for `blocked` PRs.
- Handler coverage guard: an AST scan of `kind=` literals in `reconcile.py` must equal the handler table keys (18 kinds) plus `REPORT_ONLY_KINDS` (2). There is no blanket "label failure note appears once" test: `mergequeue_wedged` can append it twice (`:3146`, `:3190`), `merged_outside_orchestrator` writes a "transition outcome" note (`:2849`), and `closed_unmerged_pr_active_labels` with no issue number adds none. The golden pins each.

**Rewritten or retired, all in step 8 (the one PR that removes test leaves).**

- `tests/test_reconcile_drift_sessions.py` (18 tests): the launch-stall, throttle, failure-kind, budget-settlement and inconclusive-probe deferral (`:105`) tests go, taking the patch on `charlie_work.reconcile.kill_process_tree` (`:664`) with them; the four session-tracking tests (`:316`, `:330`, `:393`, `:459`) stay under their names; they use real or absent pids rather than a patch, and their liveness reads still resolve through `charlie_work.worker_fate.is_alive`.
- `tests/test_reconcile_drift_session_failed.py` (12) and `tests/test_reconcile_drift_salvage.py` (12): retired, except `test_reconcile_dry_run_never_reaches_salvage_push_branch` (`:446`), which keeps its leaf name and asserts the Sidecar and remote are untouched. Patches on `charlie_work.reconcile_salvage.*` (`:390`, `:485`, `:590`, `:646`) go with the module.
- `tests/test_issue_1229_stale_branch_name_collision.py:799` (launch-stall case), the reconcile variants in `tests/test_closing_reference.py` (`:490`, `:540`, `:915`) and `tests/test_salvage_superseded_1241.py` (`:260`, `:331`), the `reconcile_salvage.py` entry at `tests/_instrumentation_kind_scanner.py:710`, and the `reconcile.py::apply_fixes` registry entry at `tests/test_dead_rework_exemption_guard.py:69`.
- Edited in place in step 9, no leaf change: `tests/test_charlie_work_drift_reclaim.py:70-76` and `tests/test_local_issues_loop_gates.py:171`, which pin `skip_dead_session_sweep`.
- Untouched: the "two list calls" contract tests (`tests/test_reconcile_drift_state.py:37`, `tests/test_fix_reconcile.py:207`), the 46 direct merge-queue detector calls, `tests/test_reconcile_apply_fixes.py`, and the direct attribute patch on `reconcile_module.is_claim_stale` (`tests/test_reconcile_drift_state.py:548`).

## 9. Migration plan

Each step is one issue and one PR. "Gates" names what the PR must satisfy beyond a green suite.

1. **Pin host effects, ordering and read counts.** Files: `tests/test_reconcile_host_effects.py`, `tests/test_reconcile_round_golden.py`. Behaviour change: none. Gates: collect-only gate (additions only); each new file under the 800-line cap; no test-to-test imports.
2. **Record what the dead-worker sweep does for Reconcile's four dispositions.** Files: `tests/test_dws_dead_worker_parity.py`. Behaviour change: none. Gates: uses `tests/_fakes_github.FakeGitHub`, since the reconcile fake has no `pr_list`.
3. **Requeue-cap check reads the State cache in hand.** `detect_aviator_stale_blocked` gains `state=None` and passes it to `_mergequeue_requeue_capped`, which falls back to the locked read only for standalone callers; `_reconcile_locked` passes `state` and `new_state`. Files: `reconcile.py`, `misc_reconcile.py`, `tests/test_reconcile_aviator.py`. Behaviour change: the PR described in 2.2 no longer defers the whole Reconcile, and the `aviator_stale_blocked` repair (remove `blocked`, re-add the merge-queue label within the cap) runs under the lock for the first time. Gates: under 15 added lines against the 3600 mark.
4. **Interim guard.** `detect_drift` gains `host_effects: bool = True`; when False the Worker block only tracks live Workers. `_reconcile_locked` passes `fix and not dry_run` on the first round and False on the verify round. Files: `reconcile.py`, `misc_reconcile.py`, the step 1 host-effects file, `tests/test_reconcile_drift_salvage.py` (one assertion). Behaviour change: read-only and dry-run Reconcile, and the verify round, stop killing, writing Sidecars and reaping; the probe counter advances once per `mop-up --fix`. A read-only report shows `issue_active_label_no_open_pr` for a dead Worker's issue only when no PR of any state links it (`reconcile.py:2206`); otherwise it shows nothing. Gates: default True keeps every direct test call unchanged, so no leaf moves.
5. **The stalled sweep owns the launch-stall Tripwire** (row as specified in section 6). Files: the three stalled-sweep modules, `tests/test_dws_stalled_decision.py`, one new shell test file. Behaviour change: a launch-stalled Worker is killed on the next Repo pass after the 5 minute grace, not at the Reconcile interval; the kill honours dry-run, sweeps orphan processes and emits `session_stalled` with `failure_kind=launch_stalled`; it is now off when `watchdog.enabled` is off and no longer depends on `reconcile_pass.enabled`; the issue returns to Ready through the dead-worker sweep, so the Restart intensity cap applies, after the hand-off delay in section 6. Gates: no new event kind; no raw primitive added to `apply_stalled.py`; run `tests/test_dws_event_kinds.py`.
6. **`mop-up --fix` runs the dead-worker sweep** (call site 2), with `_reconcile_locked` passing `skip_dead_session_sweep=True` internally for now. Files: `misc_reconcile.py` (plus the `replace` and `iter_workers` imports), `cli.py` (`--fix` help text), `tests/test_charlie_work_reconcile.py`, `tests/test_reconcile_apply_fixes_dry_run_gate.py` (add the alias to the scanned names). Behaviour change, `mop-up --fix` only: a dead Worker gets the sweep's disposition (Restart intensity cap, scope check, Park, rework restore with an open PR, immediate reap of launch-failed Sidecars) and the sweep's own events in place of `reconcile` events with Worker kinds; the sweep's GitHub reads happen before Reconcile's budget check; the result gains `dead_workers_reaped`. Gates: no new top-level `def` under `orchestration/`; `tests/test_reconcile.py:652` keeps its pinned `reconcile_pass_deferred` path because it has no Sidecars; check that the write-gate count for `misc_reconcile.py` stays 4.
7. **Reconcile stops killing.** `_reconcile_locked` passes `host_effects=False` on every round. Files: `misc_reconcile.py`, the host-effects test (tightened to "zero on every path"). Behaviour change: no Reconcile path mutates the host; `mop-up --fix` no longer kills a live Worker; a repo with `watchdog.enabled` off has no launch-stall Tripwire. Gates: land only after step 5 has soaked (section 12).
8. **Delete the Worker block, five kinds, five arms and `reconcile_salvage.py`.** Reduces `reconcile.py:1682-2022` to one Host port read, removes the arms at `:3316-3453`, and removes the tests listed in section 8. Behaviour change: none in production (unreachable since step 7). Gates: this is the only PR that removes test leaves, so the collect-only gate fails it until the operator applies `collect-gate-exempt`; write-gate count for `reconcile.py` goes 3 to 2 and exactly one exemption comment (`:3425`) retires, leaving five; `reconcile_salvage.py.count` is deleted; file-size marks are rewritten only by `scripts/refresh_file_size_ratchet.py`; the module and its last importer leave together (dormant-module guard).
9. **Delete the transition flags and eight `DriftItem` fields** (`branch`, `base_branch`, four `throttle_*`, `reason`, `failure_kind`), and rewrite the stale docstrings. Files: `reconcile.py`, `misc_reconcile.py`, `state_pr_capability_lanes.py`, the two tests that pin the flag. Behaviour change: `mop-up` JSON drift entries lose eight keys that are always null by now. Gates: no leaf removed; lower the `reconcile.py` mark.
10. **One clock sample; drop the unreachable truncation blocks.** `detect_drift` samples once from the clock Host port when `now` is not injected; `detect_mergequeue_wedged` accepts the same value; the blocks at `:2661` and `:2692` and their flags go, the reachable deferred block at `:2623` stays. Behaviour change: none with the real clock; a test that installs a fake Host clock now sees it. Gates: none beyond the suite.
11. **One snapshot per detection round.** Add `DriftSnapshot`, `gather_drift_snapshot`, `detect_all_drift` and the optional `snapshot` keyword; `_reconcile_locked` uses call site 1. Behaviour change: reads only. PR list walks drop from eight to two per fixing pass and check runs are read once per head; drift output is identical (golden). Gates: the "two list calls" tests stay green untouched; the read-count pin from step 1 is edited under the same test name; update the three "deliberately not folded" docstrings.
12. **Split `detect_drift` into `pr_pass`, `issue_pass` and `state_entry_pass`,** in place, loop bodies unchanged, hand-offs as the three result values. Behaviour change: none. Gates: declared rewrite, so the AST-equivalence gate is advisory and the golden is the binding check; say in the PR which blocks moved untouched.
13. **`apply_fixes` as a handler table.** A private run context, one handler per kind returning extra actions and a deferred flag, `REPORT_ONLY_KINDS`, and one label-repair helper (add and remove both optional, optional `to_state`) for the four arms that call `apply_issue_labels`. Behaviour change: none. Gates: the five exemption comments become two (the helper's call and the wedged `transition`); each must sit directly above its call; the raw count stays 2; `tests/test_reconcile_apply_fixes.py` is at 796 lines, so new tests go in a new file.

**Later, each its own issue, none required for the goals:** pure decision-table tests for the three passes over hand-built snapshots (keeping existing leaf names when cases move); pure repair planners with a required `write_gate` keyword; the wedge validator built from the snapshot; suppressing `issue_active_label_no_open_pr` while a Sidecar for the issue exists.

## 10. Invariants and decision records touched

- **CLAUDE.md, preserved:** every new value type is `@dataclass(frozen=True)`; no new JSON writer (the shell still saves through `save_state`); state stays in labels plus `state.json`; `reconcile` events keep the dual write via `state_path`; label strings come from `LabelConfig`; no runner or `ci_fleet` code is touched; `EXIT_RESTART_REQUESTED` is untouched; no Adapter changes; external-process errors stay values (the sweep's kill returns pids, `remove_review_checkout` returns a bool).
- **ADRs respected:** 0001 (labels lead; `escalated_labels_converged` keeps the one direction where the State cache leads), 0003 (`merged_outside_orchestrator` and `mergequeue_revoked_reason` survive unchanged), 0005 (dual write), 0006 (no new transport), 0008 (the dashboard reads `reconcile` events; payload shape is unchanged for surviving kinds). None is contradicted.
- **New ADR proposed, if the operator agrees:** "Reconcile detection is read-only on the host; a dead Worker's disposition belongs to the dead-worker sweep and the launch-stall Tripwire to the stalled sweep; `issue_active_label_no_open_pr` is the label-keyed backstop."
- **Ratchets:** file-size (only shrinks after step 4), write-gate (3 to 2, salvage baseline deleted, exemptions 6 to 5 to 2), collect-only (one exempted PR), AST-equivalence (advisory for steps 12 and 13), attachment budgets (no method added to `OrchestratorApp` or `WriteGate`).
- **CONTEXT.md:** no entry exists for the dead-worker sweep, the stalled sweep or a launch stall, and "session" is an avoided synonym the code still uses. Proposed additions are in section 12.

## 11. Risks, and the strongest argument for leaving this alone

**The argument against, as the adversarial review put it.** `detect_drift` is already tested through its interface with a fake GitHub and almost no patches, so restructuring buys no test-surface gain for the 20 non-Worker kinds, only readability. It has absorbed 40-plus issue-numbered fixes whose relative order is the behaviour, the AST-equivalence gate cannot cover a rewrite, and since #1969 the function runs unattended every 30 minutes with `fix=True` on every repo, so a subtle precedence regression relabels issues fleet-wide. A careful maintainer would extract the two things that are actually wrong (host mutation in detection, repeated fetches) and leave the three loops alone. On the dead-Worker copy: it is unreachable from the unattended path, it only diverges when an operator runs `mop-up` by hand, and `issue_active_label_no_open_pr` already backstops whatever it gets wrong.

That argument is accepted as the shape of the plan: steps 1 to 11 are exactly "the things that are wrong", and steps 12 and 13 are separable. The operator can stop after step 11 and lose nothing in safety.

**Risks.**

- **Precedence regression** (steps 12, 13). Mitigation: the golden pins order, writes and events before any move; bodies move unchanged; the run context must keep today's aliasing (`new_issues` and `new_prs` alias `new_state`, and `_escalate_issue` mutates in place).
- **Launch-stall exposure rises** (step 5). The predicate is not bounded to the launch window: for a shim-wrapped harness it is in effect a 5 minute quiet-period kill, now sampled every Repo pass. The corroborating probe and its inconclusive deferral move with it unchanged, and a Worker with no real-activity timestamp is never killed by it (`worker.py:134-139`).
- **Tripwire switch.** A repo that turns `watchdog.enabled` off loses the launch-stall kill at step 7. A code comment records a sibling repo doing so to work around shim log-mtime blindness (`orchestration/reap_loop.py:153-155`).
- **Hand-off delay** after a launch-stall kill, and a hazard that exists today: the backstop can return an issue to Ready while a dead Worker's Sidecar still exists.
- **`mop-up --fix` changes disposition** (step 6): an issue the old copy returned to Ready may be escalated by the Restart intensity cap, and the sweep spends reads before the budget check.
- **Newly active repair** (step 3): `aviator_stale_blocked` re-adds start happening on repos with a merge-queue label. Watch the first passes.
- **The backstop is narrower than the retired kinds.** It needs no PR of any state linking the issue; the Worker kinds looked only at OPEN fleet-owned PRs.
- **Step 8 needs a human** for the exemption label. If it is slow, production already behaves as designed and only dead code waits.
- **Two owners between steps 5 and 7.** The stalled sweep runs first and Reconcile's block requires a live Worker, so no double kill is expected; the transition flags must not outlive step 9.

## 12. Open questions for the operator

1. **Tripwire switch:** is it acceptable that the launch-stall kill follows `watchdog.enabled` (recommended: yes, one switch, one meaning), or must it run regardless?
2. **Cadence and grace:** should `launch_stall_grace_minutes` be raised, or the row bounded to the launch window, before it samples every Repo pass?
3. **Hand-off:** accept up to about 15 minutes between kill and Ready (recommended for now), have the stalled sweep reap, or treat a `launch_stalled` stamp on a not-alive Worker as confirmed dead?
4. **`mop-up --fix`** adopting the sweep's cap, scope check, Park path and event kinds, and losing `reconcile` events with Worker kinds: acceptable? Does any script or dashboard read the five kinds or the eight JSON keys?
5. **Read-only `mop-up`** loses its preview of dead Workers. Acceptable, or is a dry-run-safe dead-worker sweep wanted as a follow-up?
6. **Lock defect:** land step 3 first as its own issue and watch the re-adds (recommended), or hold it?
7. **Soak** between step 5 and step 7: how many days?
8. **Collect-only exemption:** one batched deletion PR (step 8) as planned?
9. **Scope:** stop after step 11, or continue through 12 and 13? Are the "Later" items wanted, and in what order against other work on these files?
10. **Wedge detector:** keep its fail-open branch validator (this plan) or validate against the round's issue snapshot?
11. **Vocabulary:** add "Dead-worker sweep", "Stalled sweep" and "Launch stall" to CONTEXT.md? Is the result key `dead_workers_reaped`?
12. **ADR:** record the outcome as an ADR? (Decided: yes, number 0016.)
