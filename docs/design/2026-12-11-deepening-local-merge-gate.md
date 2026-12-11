# Local merge gate: one package with a typed claim and a pure decide for the claimed record

**Status:** Approved by the Operator on 2026-12-11, as amended by the [decision register](2026-12-11-deepening-decisions/local-merge-gate.md). Where this document and the register differ, the register wins. The migration plan is filed as issues: see [the step list](2026-12-11-deepening-decisions/steps.md#local-merge-gate), which also says which steps an earlier defect fix already delivered, which were dropped and which sit behind a gate. Step 5 landed as a defect fix; steps 7 and 8 sit behind a gate; steps 9 to 11 and the non-test half of step 12 are deferred. Corrections to this document's facts are listed under the status line.

Corrections made on 2026-12-11, before any issue was cut from this document:

- The bound for an alternating episode is 8 relaunches and at most 9 suite runs, not eight runs (the Operator kept the per-kind caps).
- The real-process tests number 18, not sixteen.
- The side finding about `merge_alert` was wrong: `merge_alert` is a health latch that `_escalate_issue` deliberately forces to "OK", so no detail is lost. The gate Escalation still moves to `_escalate_issue(pr_number=...)`, and the dead `merge_alert` argument is dropped.
- The level file in step 9 is not a consequence of the move: `local_merge_gate_result_reused` is unregistered today and the Event kind scanner never covered the gate's forwarding wrapper. Both are fixed on their own (register the kind; teach the scanner the wrapper, honouring an explicit level).


## 1. Problem

The local merge gate is the asynchronous full-suite check on the Local path. It runs between an approved Verdict and the base advance. Behaviourally it is a state machine per record: unclaimed, suite running, green pairing held, resync, orphaned, infra relaunch, aborted, landed, Rework, escalated. In the code it has no module of its own:

- **21 functions installed on `OrchestratorApp` across six files.** `orchestration/local_merge_gate.py` has 12 (from `_local_merge_approved` at :121 to `_local_merge_error_escalate` at :933). `local_gate_finalize.py` has 2 (:51, :71), `local_gate_infra_relaunch.py` 1, `local_gate_result_reuse.py` 1, `local_landed_finalize.py` 3 (:49, :123, :200) and `local_merge_rework.py` 2 (:66, :146).
- **The splits follow the ratchet, not concepts.** The docstrings say so: `local_gate_finalize.py:3-4`, `local_gate_infra_relaunch.py:3`, `local_gate_result_reuse.py:3` and `local_merge_gate.py:49-52`. `local_merge_gate.py` is 978 lines against a mark of 1000. Deleting any satellite file only moves a function back.
- **State is loose keys.** Eight claim keys (`LOCAL_SUITE_CLAIM_FIELDS`, `local_merge_gate.py:88-97`), three relaunch counters, two passed-pairing keys (`local_gate_finalize.py:45-48`) and two abort-streak keys. The 11-key claim dict is written out twice, in adopt (`local_merge_gate.py:474-491`) and in launch (:893-907). `unescalate_reset_fields.py:81-89` and :392-409 spell gate keys again.
- **Gather, decide and apply are interleaved.** `_local_gate_poll` (:498-627) reads the result file, probes liveness, reads the clock, kills a process tree, clears the claim, records an Event and recurses into a relaunch. The same bundle (`pr_key, record, entry, branch, base_ref, live_head, decision`) is threaded through every function, and `entry` is mutated as an out-parameter.

**Concrete defect (confirmed by reading in this session, no failing test yet).** `_local_gate_launch` takes three counters that default to 0 (:766-768) and writes all three into the claim (:893-907). The infra relaunch carries all three, with a comment explaining why (`local_gate_infra_relaunch.py:63-76`). The orphan relaunch passes `orphan_count` and `infra_relaunch_count` but not `resync_count` (:606-627). The resync relaunch passes `resync_count` and `infra_relaunch_count` but not `orphan_count` (:655-676). So an orphan, then a resync, then an orphan resets the sibling counter each time and never reaches either bound of 3 (:106-107). Two earlier design passes reported reproducing the orphan half with a scratch script outside the repo. No test in the tree alternates failure kinds.

**Why tests are slow.** The bound and drift cases are reachable only through a real git repo and a real detached runner. In a Linux container they are also unreliable. `tests/_local_gate_async_fixtures.py:172` raises "pid ... still alive after ..." when a runner has exited but has not been reaped, and the critique reproduced that failure in `tests/test_local_merge_gate_result_reuse.py`. The gate already reads liveness and time through `self.host.probe` and `self.host.clock` (`local_merge_gate.py:540-542`), but no gate test uses `fake_host` (`tests/conftest.py:705`).

## 2. What already exists

- **Pure pieces, tested as values.** `local_gate_infra.py` has `SuiteOutcome` and `classify_suite_outcome` (:45-79), which are stdlib-only, and `derived_suite_timeout`, from issue #2127. `local_suite_runner.reusable_gate_result` is the reuse keying rule (issue #2125), though it reads the result file itself rather than taking it as a value. `local_approval_carry.approval_survives_head_move` is the shared carry predicate, but it is not pure: it runs `git diff` and `git patch-id` against the repo.
- **Detached runner.** `local_suite_runner.launch_suite_gate` returns a value with `ok`/`error` and never waits. Before the spawn it unlinks the prior result, pid file and stderr log (`local_suite_runner.py:224-225`).
- **Exemplars to copy.**
  - `merge_path/`: gather, pure decide over frozen facts, apply shell. `merge_path/ports.py:8-13` states the rule that a ports value holds only names the suite patches on `charlie_work.workflow`.
  - `dead_worker_sweep/`, `main_sync`, and `worker_fate.resolve_fate`, a pure resolver over an evidence value.
  - `host/`: Host ports with Real and Fake.
- **Hard-won ordering.** The skeptic lists issues #1974, #2125, #2127, #2189, #2207, #2739 and #2795 as the ones that fixed crash windows and ordering here. No issue or design doc covers consolidating the gate.

## 3. Goals and non-goals

**Goals**

- One frozen claim value and one counters value, with one decode and one encode to the record keys. The launch takes counters as a required keyword, so no call site can drop a bound.
- A pure `decide_claim` for the claimed-record half: result file, liveness, age against timeout, pid file, drift, the three relaunch bounds, and a pure abort-streak step. It is tested as a table with no repo, process or state file.
- One root package in the `merge_path/` shape. `OrchestratorApp` keeps two facades instead of 21 members, and five ratchet-driven files go away.
- Today's crash ordering of kill, state writes, Events and spawn is pinned before any rewrite and preserved after it.

**Non-goals**

- Deciding the launch chain up front. Sync merge, selection wrap, reuse and spawn each need the previous step's result, so the launch stays an apply procedure.
- Folding the walk's record checks (branch does not resolve, landed, head moved) into `decide_claim`.
- The three remaining places where counters reset after the fix (section 11). They are pinned here and left to the operator.
- Routing the gate's Escalation through `_escalate_issue(pr_number=...)`, and the lost `merge_alert` detail (section 11). Each should be its own issue.
- A new ports value, or a new Host port for the suite launch by default (section 12).

## 4. Designs considered

**Minimal (the base of this recommendation).** Puts the whole gate in `local_gate/` with two app facades, a `GateClaim` codec, and a `decide_gate` over eagerly gathered facts, with no new port. Its strength is the end state the brief agreed: one package, a typed claim, pure decide, and 19 members removed. The critique found real defects in it:
- It deletes the infra relaunch before the timeout arm stops calling it, leaving the tree red.
- It claims no test leaf is deleted, but 15 per-path leaves are.
- Its `held` claim with `pid: int | None` contradicts itself.
- It widens the heal write inside a "no change" step and leaves the release sequence implicit.
- It drops the file-size entry too late and misses an event-level file.
- Its fake launch does not scrub.

All of these are fixed below.

**Migration.** Keeps apply app-bound under `orchestration/`, adds a small pure package, and lands in nine cautious steps. It has the best value shapes (`GateCounters`, `ClaimEnd`, a required counters keyword, a staged gather with `NOT_GATHERED`) and the only list of places counters still reset. It was not chosen as the end state: `OrchestratorApp` keeps 19 gate members across five files, so the gate still has no module. Its first six steps are the first half of the plan below. Its step 9 (a context value across seven app signatures) is dropped. The bundle disappears when bodies move into the package.

**House.** The richest decide (it also covers the walk's record checks), a `GatePorts` value, a new `SuiteLauncher` Host port, and a second behaviour change for the Escalation shape. It was not chosen. `GatePorts` breaks the house rule in `merge_path/ports.py:8-13`, because no gate-driving test patches a workflow name. It reads the full suite log on every Repo pass (`read_log_tail` reads all bytes, `local_suite_runner.py:134-140`). It changes src before its own pins, it adds out-of-scope work, and it gets the marker counts wrong. Two grafts are taken from it: the `needs_*` guards and detail text built in decide.

## 5. Recommended design

### Placement

The new package is `src/charlie_work/local_gate/`, at the package root. It cannot go under `orchestration/`, because every top-level def there becomes an `OrchestratorApp` method. `local_gate_infra.py` and `local_suite_runner.py` stay where they are: the runner is launched as `python -m charlie_work.local_suite_runner`, and three tests patch `charlie_work.local_suite_runner.launch_suite_gate` by string.

| File | Contents | Imports |
|---|---|---|
| `outcome.py` | `SuiteOutcome`, `has_pytest_summary`, `classify_suite_outcome`, `LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES`, moved verbatim from `local_gate_infra.py`, which re-exports them | stdlib only |
| `model.py` | `GateCounters`, `GateClaim`, `AbortStreak`, `GateState`, the codec, `RelaunchReason`, the bounds | stdlib and `outcome` |
| `decide.py` | facts, step, guards, `decide_claim`, `decide_left_approved` | `model`, `outcome` |
| `gather.py` | `gather_claimed`, `reused_result_facts` | `local_suite_runner`, `local_gate_infra`, `local_lane`, host Protocols |
| `apply.py` | walk, `apply_claim_step`, locked writes, abort, adopt | effect modules |
| `apply_launch.py` | sync merge, selection wrap, reuse, spawn, claim write | effect modules |
| `apply_settle.py` | base advance, landed edge, `retire_landed_or_closed`, Rework routing, both Escalations | effect modules |

`__init__.py` re-exports only `outcome`, `model` and `decide`. Importing the pure surface (for example from `unescalate_reset_fields.py`) therefore loads no sqlite or process code. This is the reason for the `outcome.py` move: `local_gate_infra.py:33-34` imports `local_suite_runner` and `instrumentation`. Nothing in the package imports `charlie_work.workflow` or `charlie_work.orchestration` at module top, because of the #1798 partial-import hazard. Every file stays under 800 lines.

### Interface (signatures and types only)

```python
# local_gate/model.py
class RelaunchReason(StrEnum):           # the `reason` already on local_suite_launched
    NEW = "new"; RESYNC = "resync"; ORPHAN = "orphaned_gate"; INFRA = "infra_relaunch"

@dataclass(frozen=True)
class GateCounters:
    resync: int = 0
    orphan: int = 0
    infra: int = 0
    def bumped(self, reason: RelaunchReason) -> GateCounters: ...   # +1 on one, siblings carried; NEW rejected

@dataclass(frozen=True)
class GateClaim:                          # present iff local_suite_pid is truthy (local_merge_gate.py:160)
    pid: int | None                       # None: truthy but not a positive int, never probed or killed (:418, :539)
    process_start_time: float | None
    started_at: str | None
    log: str | None
    gate_dir: str | None
    head: str | None                      # post-sync head the suite tests
    base_sha: str | None
    argv: tuple[str, ...] | None

@dataclass(frozen=True)
class AbortStreak:
    count: int = 0
    patch_id: str | None = None

@dataclass(frozen=True)
class GateState:
    claim: GateClaim | None
    counters: GateCounters                # outlive a cleared claim
    passed_head: str | None
    passed_base: str | None
    abort_streak: AbortStreak

def decode_gate(record: Mapping[str, Any]) -> GateState: ...        # today's `int(x or 0)` reads; never fails
def claim_updates(claim: GateClaim, counters: GateCounters) -> dict[str, Any]: ...  # all 11 keys, argv as list
CLEARED_CLAIM: Mapping[str, None]                                   # the 8 claim keys; never a counter
def heal_updates(runner: RunnerFileFact, fallback_started_at: str | None) -> dict[str, Any]: ...  # exactly 3 keys
def abort_streak_updates(streak: AbortStreak) -> dict[str, Any]: ...
GATE_UNESCALATE_KEYS: tuple[str, ...]                               # for the key-ownership guard
```

```python
# local_gate/decide.py
class FactNotGathered(ValueError): ...
NOT_GATHERED: Final[NotGathered]

@dataclass(frozen=True)
class SuiteResultFact:
    head_sha: str | None; ok: bool; returncode: int | None
    duration_seconds: float | None; raw: Mapping[str, Any]   # raw: Event payloads only

@dataclass(frozen=True)
class RunnerFileFact:
    pid: int | None; process_start_time: float | None
    started_at: str | None; head_sha: str | None; alive: bool

@dataclass(frozen=True)
class ClaimedFacts:
    pr_number: int
    claim: GateClaim
    counters: GateCounters
    live_head: str
    result: SuiteResultFact | None                   # always read
    base_sha_now: str | None | NotGathered           # only with a head-matched result
    log_tail: str | NotGathered                      # only with a head-matched, undrifted result
    claim_alive: bool | NotGathered                  # only without one
    age_seconds: float | NotGathered                 # only while alive
    timeout_seconds: int | NotGathered               # only while alive
    runner_file: RunnerFileFact | None | NotGathered # only when the claim is dead

def result_counts(result: SuiteResultFact | None, claim: GateClaim) -> bool: ...  # stale-epoch rule
def needs_liveness(facts: ClaimedFacts) -> bool: ...
def needs_log_tail(facts: ClaimedFacts) -> bool: ...  # after the drift rule
def needs_runner_file(facts: ClaimedFacts) -> bool: ...

class StepKind(StrEnum):
    WAIT = "wait"; HEAL = "heal"; RELAUNCH = "relaunch"
    FINALIZE = "finalize"; ROUTE_REWORK = "route_rework"; ESCALATE = "escalate"

class ClaimEnd(StrEnum):                 # one value per write sequence that exists today
    KEEP = "keep"                        # WAIT, HEAL
    CLEAR = "clear"                      # orphan or drift, cleared even when escalating (:606-608, :655-657)
    TIMED_OUT = "timed_out"              # kill, clear, then local_suite_result{timed_out}, tail read after kill (:545-561)
    RESULT_RECORDED = "result_recorded"  # clear + passed pairing + local_suite_result in one locked write (:681-701)

@dataclass(frozen=True)
class GateStep:
    kind: StepKind
    claim_end: ClaimEnd
    counters: GateCounters               # what the next claim write carries
    relaunch_reason: RelaunchReason | None = None
    suite_outcome: SuiteOutcome | None = None
    heal: RunnerFileFact | None = None
    escalation_reason: str | None = None # local_merge_error | local_merge_gate_infra_exhausted
    detail: str | None = None            # today's operator text, byte for byte

def decide_claim(facts: ClaimedFacts, bounds: GateBounds = DEFAULT_BOUNDS) -> GateStep: ...

@dataclass(frozen=True)
class AbortStep:
    streak: AbortStreak
    escalate: bool
    detail: str | None

def decide_left_approved(streak: AbortStreak, reviewed_patch_id: str | None,
                         bounds: GateBounds = DEFAULT_BOUNDS) -> AbortStep: ...
```

```python
# local_gate/gather.py (reads only; no app)
def gather_claimed(*, pr_number: int, claim: GateClaim, counters: GateCounters, live_head: str,
                   paths: SuiteGatePaths, repo_root: Path, base_ref: str, dispatches_dir: Path,
                   state_file: Path, probe: ProcessProbe, clock: Clock) -> ClaimedFacts: ...
def reused_result_facts(*, pr_number: int, claim: GateClaim, counters: GateCounters,
                        result: Mapping[str, Any], base_sha_now: str | None, log_tail: str) -> ClaimedFacts: ...

# local_gate/apply.py (drivers; imported from here, not re-exported)
def run_gate_pass(app: Any, *, write_gate: WriteGate) -> list[dict[str, Any]]: ...
# local_gate/apply_launch.py
def launch(app: Any, write_gate: WriteGate, subject: GateSubject, entry: dict[str, Any], *,
           reason: RelaunchReason, counters: GateCounters) -> bool: ...   # no default for counters
# local_gate/apply_settle.py
def retire_landed_or_closed(app: Any, *, write_gate: WriteGate, pr_key: str, record: dict[str, Any],
                            issue_number: int, issue_live: bool, branch: str, base_ref: str,
                            head: str) -> dict[str, Any] | None: ...

# orchestration/local_merge_gate.py: all that stays app-bound
def _local_merge_approved(self) -> list[dict[str, Any]]:
    return run_gate_pass(self, write_gate=self.write_gate)
def _local_landed_or_closed_skip(self, *, pr_key, record, issue_number, issue_live, branch, base_ref, head): ...
```

`GateSubject` is a package-internal frozen value holding pr_key, pr_number, issue_number, branch, base_ref and the Verdict mapping. It replaces the bundle inside the package and is not exported.

### What is hidden behind it

- The 15 gate record keys, and which subset each write touches: launch and adopt write 11, a clear nulls 8, heal writes 3.
- Which relaunch bumps which counter, the four bounds and their off-by-ones (`count + 1 > max` for relaunches, `streak >= limit` for the abort streak), and the patch-id re-baseline (`local_landed_finalize.py:211-215`).
- The stale-epoch rule (:521-523), the drift rule (:647-650), infra versus code classification, and the heal rule.
- Read order: result, then liveness, then age and timeout, then pid file. Also the release sequences per `ClaimEnd`.
- Which Event kinds each step records. `local_suite_ok` with `duration_seconds` is a contract, because `local_gate_infra.py:136-154` reads it back to derive the timeout.
- One gate per repo, adopt after a lost claim write, the green pairing hold, and the whole launch chain.

### Call sites before and after

The orphan relaunch at `local_merge_gate.py:606-627` builds a counter by hand and omits `resync_count`. After the change:

```python
# decide.py
nxt = facts.counters.bumped(RelaunchReason.ORPHAN)
if nxt.orphan > bounds.max_orphans:
    return GateStep(StepKind.ESCALATE, ClaimEnd.CLEAR, facts.counters,
                    escalation_reason="local_merge_error", detail=orphan_detail(nxt.orphan - 1, facts.pr_number))
return GateStep(StepKind.RELAUNCH, ClaimEnd.CLEAR, nxt, relaunch_reason=RelaunchReason.ORPHAN)

# apply.py
step = decide_claim(gather_claimed(...))
_end_claim(app, write_gate, subject, facts, step)          # dispatch on step.claim_end only
if step.kind is StepKind.RELAUNCH:
    return launch(app, write_gate, subject, entry, reason=step.relaunch_reason, counters=step.counters)
```

The caller at `local_lanes.py:161`, `merges = self._local_merge_approved()`, is unchanged. The six class-level patches in `tests/test_local_issues_loop_gates.py` (:427, :449, :473, :497, :538, :561) and the 80 `_local_merge_approved()` test calls (79 on `app`, one on `restarted`) keep intercepting.

## 6. Dependency strategy

- **state.json:** local-substitutable. The walk loads the record once, and `decode_gate` turns it into facts. Each package write is a lexical `with state_lock(...)`, load, merge, `write_gate.record_event(...)` with a literal kind, then `write_gate.save_state`. This keeps the lock scanner and the dual write to events.db (ADR-0005). It also makes each kind visible to `_EMIT_FUNCS` (`tests/_instrumentation_kind_scanner.py:59`).
- **GitHub:** the existing `LocalFileGitHub`. Label edges go through `write_gate.transition(app.gh, app.config.labels, ...)`.
- **git:** gather reads through module objects (`local_lane.resolve_ref_sha`, `local_lane.branch_head_sha`). The effects stay in the shell. `merge_branch_into_base` is called as `local_lane.merge_branch_into_base`, so a test can patch the defining module.
- **Processes:** liveness uses the existing Host port `probe`, passed into gather as an argument. Kill uses `write_gate.kill_process_tree`. Spawn uses `local_suite_runner.launch_suite_gate` through the module object, which still runs Popen, never waits and returns errors as a value. There is no new port by default.
- **Clock:** the existing Host port `clock`. Decide receives numbers.
- **Filesystem:** the suite artifacts are read through `local_suite_runner.read_gate_result`, `read_gate_pid` and `read_log_tail`, and only on the paths that read them today.
- **No ports value.** No gate-driving test patches a name on `charlie_work.workflow`. The one workflow helper the shell needs, `_truncate_for_event`, is resolved at call time.

## 7. Testing

**Characterization first (step 1, no src change)**

- **Write journal** (`tests/_local_gate_journal.py`). It wraps `charlie_work.write_gate.save_state` to record per save the changed gate keys, `status` and the Event kinds. It also wraps `kill_process_tree` and `local_suite_runner.launch_suite_gate`. The fake launch scrubs result, pid file and stderr log exactly as `local_suite_runner.py:224-225` does, writes the pid file, and returns `UNALLOCATABLE_PID` (`tests/_local_gate_async_fixtures.py:97`). The journal also records when `read_log_tail` runs relative to the kill. It installs `fake_host(probe=..., clock=...)`.
- **Table** (`tests/test_local_gate_characterization.py`), driven through `app._local_merge_approved()`:
  - running;
  - timeout below and at the infra bound;
  - heal (asserts exactly three keys);
  - orphan below and at the bound;
  - drift below and at the bound;
  - green then merged, and green then deferred;
  - red with a summary, and red without one below and at the bound;
  - stale-epoch result;
  - malformed claim pid;
  - left approved, at the streak limit, and with a re-baseline;
  - reuse hit, and reuse hit then drift;
  - adopt after a lost claim write;
  - the three walk aborts.
- **Behaviour pins:**
  - **Alternation.** Orphan, then drifted result, then orphan, asserting today's sibling reset. Step 5 flips it under the same name.
  - **Counter resets.** The three places counters still reset after the fix.
  - **Probe call log.** Zero probes when a head-matched result exists; pid file probed only for a dead claim.
  - **Landed finalize.** A deferred landed finalize does not hold the gate (`local_merge_gate.py:233-243`).
  - **Left approved.** The non-approved arm clears a stale green pairing before anything else (:163-166).
- **Crash windows.** Make the Nth journal entry raise in the launch and timeout sequences, then run a fresh pass and assert recovery: adopt with no second spawn, a relaunch within its bound, never a merge without a result.
- **Key shape.** The exact 11 launch keys, 8 cleared keys and 3 heal keys.
- **Direct scrub test** (`tests/test_local_suite_runner.py`): stale result, pid file and stderr log are gone after `launch_suite_gate`. This takes over the only existing pin of the scrub (`tests/test_local_merge_gate_async.py:570`) before that test is rewritten.

**At the new interface**

- `tests/test_local_gate_model.py`:
  - decode on empty, legacy, None and malformed records;
  - the round trip;
  - `CLEARED_CLAIM` never names a counter;
  - `bumped` moves exactly one field.
- **Key-ownership guard.** Gate keys in `unescalate_reset_fields` are model keys, with the two Rework attempt keys as named exceptions.
- `tests/test_local_gate_decide.py`:
  - one parametrized table over every (`StepKind`, `ClaimEnd`) pair and each bound at max and max plus one, with exact detail strings;
  - `decide_left_approved` rows;
  - properties: no relaunch lowers any counter, and any alternation of orphan, resync and infra escalates within 3 + 3 + 2 relaunches;
  - `FactNotGathered` raised when a guard and the table disagree.
- `tests/test_local_gate_gather.py`: tmp_path artifacts with `FakeProcessProbe` and `FakeClock` passed as arguments, asserting read order through the probe's calls.
- **Apply tests.** The characterization file becomes the apply test at the new interface, because its entry point does not change. In step 12 it is renamed `tests/test_local_gate_apply.py` with every leaf kept.

**Existing tests and their patch sites**

- **`tests/test_local_merge_gate_async.py`** (780 lines, implicit cap 800). Four tests are rewritten in place with their leaf names kept, onto seeded claims and the fake host:
  - `test_dead_pid_missing_result_relaunches_bounded_then_escalates`
  - `test_resync_bound_escalates_when_base_never_settles`
  - `test_result_for_wrong_head_is_not_accepted`
  - `test_malformed_result_file_is_never_green`

  The other 16 stay end to end. The file must not grow. `_strip_claim_fields` (:114) moves onto the codec.
- **`tests/test_local_gate_infra.py`.** The pure tests are untouched. The three bound and timeout integration tests are rewritten in place, and their import (:28) moves to `charlie_work.local_gate`.
- **`tests/test_local_landed_finalize.py`.** The three patches on `local_gate_finalize.merge_branch_into_base` (:467, :540, :585) are repointed to `charlie_work.local_lane` in step 10. This is the only retargeted patch site. The import at :57 moves.
- **`tests/test_fleet_repo_retirement_integration.py:172`.** The strict tripwire entry `_local_gate_launch` is replaced by `_local_merge_approved`. The primitive tripwire on `launch_suite_gate` (:184) stays.
- **`tests/_instrumentation_kind_scanner.py:611-631`.** The two forwarding-wrapper entries are deleted in step 11, because the scanner fails on a stale entry.
- **`tests/baselines/post_campaign_surface_additions/`.** 19 marker files are deleted, each in the step that removes its member. `_PRE_CAMPAIGN_MEMBER_SURFACE` stays 132 (`tests/test_workflow_delegation_l00.py:60`, :603-615).
- **Unchanged:** `test_local_merge_gate_result_reuse.py`, `test_local_merge_gate_env.py`, `test_local_issues_merge_gate.py`, `test_local_lane.py`, `test_local_issues_loop_gates.py`.

## 8. Migration plan

**Bookkeeping that applies to every step:**

- **New modules.** Wire each one in the same PR, using the dotted import form, or the dormant-island test fails.
- **Removed `OrchestratorApp` members.** Delete each member's marker file in the same PR.
- **Deleted orchestration modules.** Each one drops three per-path leaves:
  - `test_no_new_direct_host_reads` (`tests/test_host_ports_guard.py:197`);
  - `test_no_direct_is_pid_alive` (:278);
  - `test_no_hardcoded_escalated_blocked_pair` (`tests/test_sink_statuses_no_literal_pair.py:67`).

  Add their ids to the retired lists from step 2.
- **File-size entry.** The PR in which `local_merge_gate.py` first reaches 800 lines or fewer must carry the output of `scripts/refresh_file_size_ratchet.py`, or `tests/test_file_size_ratchet.py:500` fails.
- **AST-equivalence gate.** Advisory except in step 3. Declare each rewrite.

1. **Characterization pins** (section 7, including the direct scrub test).
   - Files: `tests/_local_gate_journal.py`, `tests/test_local_gate_characterization.py`, `tests/test_local_suite_runner.py`, `tests/_local_gate_async_fixtures.py` (`_seed_dead_claim` gains counters).
   - Behaviour change: none. Gates: additions only. Parametrize so the test-module attachment fence holds, and split the table if it exceeds 800 lines.
2. **Retired-id lists for the two per-path scans that lack one.** Empty `_RETIRED_HOST_READ_MODULES` in `tests/test_host_ports_guard.py`, beside `_RETIRED_LIVENESS_MODULES` (:57), and the same in `tests/test_sink_statuses_no_literal_pair.py`. Fix the two stale `_RETIRED_MODULES` mentions in `tests/test_host_ports_guard.py` (:26-28 and :55-56).
   - Behaviour change: none. Skip this step if the operator prefers the Escape hatch.
3. **Move the outcome classifier.** Move `SuiteOutcome`, the summary markers, `classify_suite_outcome` and the infra bound to `local_gate/outcome.py`, re-exported from `local_gate_infra.py`. Create `local_gate/__init__.py`. Add `local_gate` to `SCAN_TARGETS` (`tests/test_host_ports_guard.py:46`) at baseline 0.
   - Behaviour change: none. A verbatim move, so the AST-equivalence gate applies.
4. **Codec and required counters.** Add `model.py`. Adopt and launch write `claim_updates`, and the clear writes `CLEARED_CLAIM`. `_local_gate_launch` takes `counters: GateCounters` with no default, and the four call sites reproduce today's values exactly, including the two drops, now visible as code. Field tuples and bounds stay importable from their old modules as aliases. Add `tests/test_local_gate_model.py`.
   - Behaviour change: none. The edit to `local_merge_gate.py` must be net negative, because it is 22 lines under its mark.
5. **Carry all three counters.** The orphan and resync sites pass `decode_gate(record).counters.bumped(reason)`. The reuse hit carries the launch's counters into its settle. Flip the alternation pin and add a row that reaches a bound.
   - Behaviour change:
     - An orphan relaunch no longer resets `local_suite_resync_count`, and a resync relaunch no longer resets `local_suite_orphan_count`.
     - A drift right after a reuse hit counts from the launch's counters, not the pre-launch snapshot.
     - `local_suite_launched` shows the carried sibling counts.
     - An alternating episode now escalates to the Operator queue (`local_merge_error`) within 8 relaunches. Today it relaunches without limit.
     - A `reason=new` launch still starts at zero.
6. **Abort streak as a pure step.** `decide.py` with `decide_left_approved`. The walk keeps the order: abort (kill, clear, Event), then one streak write, then Escalation. Delete `_local_gate_abort_streak_tick` and its marker.
   - Behaviour change: none.
7. **Decide and gather for the no-result half.** Add the facts, step, guards and `decide_claim` (the full table, including result rows), plus `gather.py` and `apply.py` with `apply_claim_step` and the package's locked write. `_local_gate_poll` becomes a delegate that gathers, decides and applies WAIT, HEAL, the timeout (`ClaimEnd.TIMED_OUT`, kill then clear then Event, tail read after the kill), and orphan. A head-matched result still goes to the untouched `_local_gate_resolve_result`. `_local_gate_infra_relaunch` stays, because the result half still calls it. Add the decide and gather tests.
   - Behaviour change: none. The probe call-log pins prove the reads are unchanged.
8. **The result half.** `RESULT_RECORDED`, FINALIZE, ROUTE_REWORK, and resync and infra from a result. The reuse hit builds `reused_result_facts`. Delete `_local_gate_resolve_result`, `_local_gate_infra_relaunch` (two markers) and `orchestration/local_gate_infra_relaunch.py` (three retired ids). `local_merge_gate.py` most likely crosses 800 lines here, so the ratchet entry goes in this PR.
   - Behaviour change: none.
9. **The launch chain.** Move `_local_gate_launch`, `_local_gate_try_reuse`, `_local_gate_adopt` and `_local_gate_live_runner_meta` to `apply_launch.py` (four markers). Delete `orchestration/local_gate_result_reuse.py` (three retired ids). Add `src/charlie_work/event_levels/local_merge_gate_result_reused.level`, because its emit site becomes literal and visible. Update the retirement tripwire tuple.
   - Behaviour change: none. `tests/test_local_merge_gate_env.py` checks that the `launch_suite_gate` string patch still intercepts.
10. **The settle half.** Move the finalize, landed and Rework halves to `apply_settle.py`. Pass `tested_head` explicitly to the base advance instead of re-reading `local_suite_head` from a record copy (`local_gate_finalize.py:135-136`), with the same values. `_local_landed_or_closed_skip` becomes a facade. Delete `local_gate_finalize.py`, `local_landed_finalize.py` and `local_merge_rework.py` (nine retired ids, six markers). Repoint the three `merge_branch_into_base` patches. The Escalation keeps its locally bound literal (issue #750 guard).
    - Behaviour change: none.
11. **The walk.** `run_gate_pass` takes over the walk and the in-flight seed. Delete `_local_gate_any_in_flight`, `_local_gate_event`, `_local_gate_update`, `_local_gate_clear_claim`, `_local_gate_abort` and `_local_gate_poll` (six markers). Delete the two kind-scanner allow-list entries. Update the comments that name deleted modules. Do not add lines to `local_lanes.py` (1,590 against 1,600).
    - Behaviour change: none. After this step 2 of the 21 gate members remain.
12. **Retire the aliases and rename.** Rewrite the seven slow bound tests in place, with leaf names kept. Point test imports at `charlie_work.local_gate`, drop the aliases, and rename the characterization file to `tests/test_local_gate_apply.py`.
    - Behaviour change: none. The collect-only gate passes, because names are kept and the rename is a relocation.

Steps 7 and 10 are the largest. If either is too big for one Worker, split it at a decide arm (7) or at the Rework/finalize boundary (10), never between a module's creation and its wiring.

## 9. Invariants and decision records touched

- **CLAUDE.md invariants:**
  - **Frozen value objects.** Every new type is `@dataclass(frozen=True)`.
  - **Atomic writes.** State goes only through `write_gate.save_state`. The runner keeps `write_json_atomic`.
  - **Labels from `LabelConfig`.** Label edges go through `write_gate.transition` with `LabelConfig`.
  - **Events.** They keep the dual write through `write_gate.record_event`.
  - **Non-blocking launch.** The launch stays Popen and never waits, and launch errors stay values.
  - **Unchanged.** `EXIT_RESTART_REQUESTED` and runner allocation are untouched.
- **ADRs:**
  - **0001 and 0005.** Respected.
  - **0009.** Untouched, because there is no new launch port.
  - **No ADR contradicted.** A new ADR is optional (section 12). The record keys are frozen in practice as a cross-version contract: during a self-deploy an old and a new supervisor read each other's claims, so no step renames a key.
- **CONTEXT.md:**
  - **Terms used:** Local path (never "Local lane"), Verdict (the code's `decision` is named Verdict in new prose), Rework, Escalation, Operator queue, Host port, Repo pass, Escape hatch.
  - **Proposed additions:** local merge gate, gate claim, gate episode, relaunch counters, green pairing (section 12).

## 10. Risks

- **Crash ordering.** It is the gate's real correctness, and steps 7 to 11 are rewrites with no AST cover. The journal sees order at the save, kill and spawn boundary, but not every interleaving with a runner that exits mid-pass. Eighteen real-process tests stay for that reason.
- **A race this design keeps.** The result is read before liveness. A runner that writes its result and exits between the two reads is treated as an orphan, and a red result is then scrubbed and the suite reruns. The staged gather keeps this window exactly. Closing it is a separate behaviour change.
- **Decode normalization.** A stored `True`, string or float pid must decode as "claimed, never probed". Getting this wrong either strands a claim or kills an unrelated pid.
- **More Escalations after step 5.** Operators will see `local_merge_error` Escalations that never fired before. That is intended, but it will look like a regression on deploy day.
- **Counter resets that remain.** A relaunch whose worktree attach fails returns without escalating (:801-805), and the next Repo pass launches as new. A stale green pairing is dropped and relaunched as new. A crash between the claim clear and the relaunch's claim write also resets. A repo that hits these can still relaunch without bound.
- **Patch-site drift.** The repointed patches only intercept while the package calls through module objects. A later `from charlie_work.local_lane import merge_branch_into_base` would silently bypass them.
- **Out-of-tree callers.** Removing 19 members breaks any Operator script that calls `app._local_gate_*`.
- **Linux unreaped runners.** An exited but unreaped runner reads as alive in this container. Whether a long-lived Linux supervisor sees the same thing was not checked.
- **Side finding, not fixed here.** `_local_merge_error_escalate` passes `issue_extra={"merge_alert": detail}` (`local_merge_gate.py:958`), but `_escalate_issue` overwrites it with `"OK"` (`escalation.py:406`). The detail survives only in the `local_merge_failed` Event.

**The strongest argument for leaving this alone** (the skeptic's, unsoftened): the gate's correctness lives in the order of file and state writes across crashes: pid file before suite, claim plus Event in one locked write, and the adopt and heal paths. That ordering is pinned only by slow end-to-end tests on real processes, and it took at least seven issues to get right (#1974, #2125, #2127, #2189, #2207, #2739, #2795). A snapshot, decide and apply rewrite has to reproduce every interleaving without the AST-equivalence gate, for the Local path, which serves repos with no remote and is a minority deployment. The two dropped counters can be fixed with two keyword arguments, and the three Escalation copies with a `pr_number=` argument, for a fraction of the risk.

The plan answers this partly by sequencing: steps 1 to 5 alone fix the defect at low risk. Stopping after step 5 is a legitimate outcome.

## 11. Open questions for the operator

1. **The bound in step 5.** Is 8 relaunches (3 + 3 + 2), so at most 9 suite runs, the bound you want for an alternating episode, or should there be one combined relaunch bound per gate episode?
2. **The three remaining resets.** Close them in this work, or pin them and file separately? They are: attach failure without Escalation, a stale green pairing relaunched as new, and a crash between clear and relaunch.
3. **`charlie unescalate`.** Should it reset the resync and orphan counts by name, as it does the infra count, now that they survive relaunches?
4. **End state.** Two facades with apply in the package (recommended), or stop after step 8 with apply app-bound under `orchestration/`, which keeps every patch site?
5. **Collect-only gate.** Retired skipped ids (step 2), or `collect-gate-exempt` on the PRs that delete modules (steps 8 to 10), and if so, batched into one PR?
6. **Real-process tests.** Is it acceptable to rewrite seven slow real-process tests onto the fake Host port, and which of the remaining eighteen must stay real?
7. **A Host port for the suite launch.** If yes, CONTEXT.md's Host port definition gains it, and its fake must scrub artifacts. Should its Real catch every exception as ADR-0009 does for the reviewer launch?
8. **Vocabulary.** Add local merge gate, gate claim, gate episode, relaunch counters and green pairing to CONTEXT.md?
9. **Separate issues.** File the gate Escalation's move to `_escalate_issue(pr_number=...)` and the dropped `merge_alert` detail as separate issues?
10. **ADR.** Does the gate as a gather, decide and apply package, with counters carried across every relaunch and record keys frozen across self-deploy, warrant an ADR?
11. **Event level.** Should `local_merge_gate_result_reused` be `info`?
12. **Sequencing.** Other Local path candidates touch the same files (the hand-written lock, load, save sites and the copied Rework dispatch). Which goes first, and should those files be quiet while steps 7 to 11 land?
13. **Linux.** Is a supervisor on Linux a supported deployment, given that unreaped runners read as alive?
