# Rework launch decision per PR, with the Restart intensity cap rule stated once: Design

**Status:** Approved by the Operator on 2026-12-11, as amended by the [decision register](2026-12-11-deepening-decisions/rework-launch-decision.md). Where this document and the register differ, the register wins. The migration plan is filed as issues: see [the step list](2026-12-11-deepening-decisions/steps.md#rework-launch-decision), which also says which steps an earlier defect fix already delivered, which were dropped and which sit behind a gate. Step 6 is dropped and step 10 landed as a defect fix; steps 4 and 5 sit behind a gate; the Restart intensity ADR is number 0012.

## 1. Summary

Rework dispatch decides what to do with each candidate PR twice (once for dry-run, once live), and the live copy performs two effects while it decides. The cap that bounds Restart intensity is compared at 15 places in six files (the knob is also reused as the throttle re-arm budget at dead_worker_sweep/decide_reap.py:53, which is not Restart intensity), with two comparison conventions and two precedence orders. This design puts the per-PR rule behind one pure function with two callers, turns the two mid-classification effects into requests with an explicit fallback, and gives the cap comparison one owner. Effects, stamps, State cache writes and the claim stay where they are.

## 2. Problem

Every path:line below was opened while writing this document. Counts marked "survey" come from the architecture survey and its verification pass and were not recounted.

**Two copies of one rule.** `_dispatch_rework_impl` (src/charlie_work/orchestration/state_dispatch_rework.py:44, 1566 lines and 34 `continue` statements per the survey) classifies each Rework candidate in a dry-run loop at :261-336 and again in a live loop at :467-681. The dry-run copy says it mirrors the live one at :269, :327-332 and :340. Both read the same facts: reviewed head and reviewed patch identity from the State cache, live head from the `pr_list` row, the windowed redispatch, worker-death and blocked-environment stamps, the persisted throttle flag, and (only when the head moved) `gh.pr_diff` and the conflict probe.

**Effects in the middle of the live copy.** At :522-558 the live loop reaps an idle foreign writer through `_wf._reap_idle_foreign_writer`, then takes the state lock, stamps the reap, appends a `dispatch_blocked_environment_reaped` Event and saves. At :635 it Salvage-pushes through `self._salvage_rework_stranded_commits`. Both results choose the outcome: a successful reap makes the PR a launch candidate with no head checks (:559-560), a successful Salvage routes it to review (:636). That is why the dry-run copy cannot simply call the live one.

**The cap rule has no owner.** CONTEXT.md:198 defines Restart intensity. Comparisons against `watchdog.max_auto_redispatch`:

| Moment | Operator | Sites |
|---|---|---|
| Before starting another attempt | `>=` | state_dispatch_rework.py:277, :302, :311 (dry-run) and :489, :610, :619 (live) |
| After adding this attempt's stamp | `>` | state_dispatch_rework.py:1427; dead_worker_sweep/effects_rework.py:307, :313, :620; worker_launch_outcome.py:399, :526; orchestration/dispatch_state.py:889 (a pre-attempt scan over already persisted dispatch_failed stamps that adds no stamp but still uses `>`); dead_worker_sweep/decide_dead_sessions.py:175; dead_worker_sweep/decide_redispatch.py:56 |

The two conventions agree only if every reader knows which one a site uses. The sites also differ in ways that are easy to normalise by accident:

- Precedence. Dispatch tests the no-op cap before the paired death count (:610 then :619). The sweep tests the death loop first (effects_rework.py:303-308 then :309-314).
- Death tally. Dispatch counts windowed deaths (:605). The sweep's restore counts what `_credit_worker_death` returns, which is the raw history plus this death (effects_rework.py:285, dispatch_selection.py:386-438), except on the throttle or immediate arm, where it reads the windowed list instead (:287), and only the throttle arm later persists it (:375).
- Double stamp. A successful Rework launch stamps `redispatch_at` (state_dispatch_rework.py:1424-1426, :1456) and the later death of that Worker stamps it again (effects_rework.py:258-264). Read from the code, not run.
- Throttle. The restore and pre-review routes never escalate on a provider-throttle death (effects_rework.py:303-314, :619-620). `redispatch_verdict` skips the stamp but still compares (decide_dead_sessions.py:172-175).
- Persistence. The pre-review route adds a stamp for its comparison and does not persist it when it does not escalate (effects_rework.py:602-608, :664-671). The no-open-PR reclaim persists (dead_sessions_reclaim.py:202).
- Naming. The no-op cap persists `redispatch_cap_exceeded` (:793) while its Event says `no_op_rework_cap_exceeded` (:806).
- Clock. Window starts are read from the wall clock (dispatch_selection.py:464, :499, :533; no_op_checkpoint.py:62). Stamps mostly come from the Host port clock (state_dispatch_rework.py:544, :1423; effects_rework.py:263), but the death credit stamps from the wall clock (dispatch_selection.py:432).

**Fresh side.** The live fork of `_dispatch_impl` scans the State cache at dispatch_state.py:852-890 and filters with six exclusions at :895-904. The dry-run fork has its own scan at :343-368 with no `dispatch_failed` / `escalated` arm, filters with five exclusions at :387-395, and calls `self._is_dispatchable(issue)` without the operator-claim set (:390).

**Defects found.** (1) The fresh dry-run reports "would dispatch" for an issue the State cache marks `escalated` or past the `dispatch_failed` cap. Confirmed by reading; reporting only. (2) The rework dry-run report (:408-433) has no `review_blocked_retry` or `salvaged_to_review` keys, where the live report has both (:944-961), and it reports an Escalation where the live path would reap or Salvage. Confirmed by reading; these follow from not applying effects and are not live-path bugs. No defect was confirmed by a failing test, and no pytest file was run for this document. Two facts were checked by running code: the repo's write-gate scanner counts 20 raw primitives in state_dispatch_rework.py against a baseline of 36 and 25 in dispatch_state.py against 30, and `PROVIDER_THROTTLE_EXEMPT_KINDS` equals `PROVIDER_THROTTLE_FAILURE_KINDS` today.

## 3. What already exists

- **Prior partial steps in these two functions.** The worker launch permit (`worker_launch_gate`, issues #2041 and #2055), the launch-outcome recorder (`worker_launch_outcome`, issues #3098 to #3100), `dispatch_empty_pass` (#3139), `_select_rework_candidates` shared by both branches "so the two cannot drift" (state_dispatch_rework.py:364-376), `ReviewDispatchSelection` for review dispatch (#617), the live-Worker deferral helper shared by both branches (#2051, live_worker_deferral.py:110), and `_rework_candidate_conflict_blocked` (orchestration/helpers_rework.py:13).
- **Two pure cap verdicts in the sweep,** with different shapes: `decide_redispatch_cap` (decide_redispatch.py:29-61) and `redispatch_verdict` (decide_dead_sessions.py:158-184). The sweep also keeps a "pure copy" of one window reader (decide_common.py:223).
- **Exemplars to copy.** `merge_path/` (gather, pure decide over frozen facts, apply shell, and a ports value whose rule is "a port is only for a name the suite reaches through `charlie_work.workflow`", merge_path/ports.py:10-13); `worker_fate.resolve_fate` (worker_fate.py:501, a pure resolver over an evidence value); `host/` (a Host port with Real and Fake).
- **Guards that shape this design.** The writer guard asserts exactly 4 `entry["redispatch_at"]` assignments across a fixed file list (tests/test_charlie_work_redispatch_windows.py:180). The escalation-reason guard derives reasons from literal `reason=` arguments of `_escalate_issue` and requires the set of dynamic reason expressions to equal an allowlist exactly (tests/_escalation_reason_scan.py, tests/test_issue_1683_review_dispatch_deescalation.py:423-488). The collect-only gate fails a PR that removes a test leaf name unless the same leaf reappears in a sibling module or the operator applies the `collect-gate-exempt` Escape hatch label (src/charlie_work/collect_only_gate.py:86-105). The file-size ratchet requires marks to be a fixed point of the refresh script (tests/test_file_size_ratchet.py:500). The dormant-module guard fails on a tested module with no importer in `src/` (tests/test_dormant_fleet_marking.py:503).

## 4. Goals and non-goals

**Goals**

- One statement of "what should happen to this Rework candidate PR", used by the dry-run and the live path.
- The reap and the Salvage push become requests in the decision value, each with the outcome to use when the remedy is not tried or does not work.
- One owner for the Restart intensity comparison, the no-op and paired-death arithmetic, the throttle and deterministic-kind rules, and which remedy goes with which cap.
- Every step leaves the tree green and changes no behaviour, except one named step.

**Non-goals**

- A Dispatchable module for fresh dispatch. Only the State cache exclusion scan is extracted.
- Moving stamps, State cache writes, the three cap escalation write blocks (state_dispatch_rework.py:774-927), review routing, the live-Worker deferral or the claim. Their order is the constraint this design protects by not touching them.
- Unifying any divergence listed in section 2. Each is pinned, then left for the operator (section 12).
- Changing the window clock, the `record_failed_launch` signature, or the Local path's own rework step.
- A context object, a State cache store, or a new ports value.

## 5. Designs considered

**Minimal.** Three single-file root modules. `plan_rework_launch(pr, pr_entry, issue_entry, ...)` takes raw mappings and two thunks and returns `(action, reason, try_first)`; `restart_intensity.assess(entry, watchdog, now, finished=...)` returns three named caps plus the stamps to persist. It has the smallest interface and the best inventory of real divergences. Not chosen because it hides two behaviour changes inside steps labelled as none (it moves window arithmetic to the Host port clock, and it returns stamps for callers to write back although the pre-review route deliberately does not persist its comparison stamp), its plan value omits the tripped count the reap stamp needs (state_dispatch_rework.py:549), and feeding `ri.stall.reason` into `_escalate_issue` breaks the escalation-reason guard. Grafted from it: lazy facts as thunks asserted with raising thunks, the divergence inventory as characterization tests, the throttle-set equality pin, and the thin fresh side.

**Migration-first (chosen, with fixes).** `restart_intensity.py` owns the comparison through a `Moment` input and lands with the sweep's two pure verdicts as its first callers. A `rework_launch/` package returns Launch, Wait, RouteToReview, Escalate or TryRemedy per PR. The dry-run adopts first and reports the fallback; the live copy adopts second and runs the remedy with the code already there. Stamps and writers do not move, so the writer guard holds untouched. Chosen because behaviour is preserved by construction and each new module has real callers before old code goes. Fixes applied here: guard predicates plus a `FactNotGathered` exception are replaced by thunks; `Exhausted` carries no reason string, so reasons stay literal at each `_escalate_issue` site; the file-size mark edit and the collect-only gate are named in the steps that meet them; new tests go in new files; the temporary partition shim and the step that collapsed the three escalation blocks are dropped from this round.

**House (merge_path shape).** `decide_rework_launch` as a step function that can return `NeedsFact`, plus `preview_rework_launches` and `run_rework_launches` drivers, a late-bound ports value, `record_on_entry` and `escalate_in_state`. It had the best guard awareness and characterization ideas. Not chosen because it widens the round into a rewrite of review routing, the deferral and all three escalation write blocks, labels a throttle behaviour change as none, breaks the writer guard without listing it, and adds ports for names no test patches. Grafted from it: literal reasons at escalation sites, the wall clock for windows until a named step, effect-order and result-key-set characterization, and the rule that the `# event-consumer:` annotation travels with its Event.

## 6. Recommended design

### 6.1 Placement

- `src/charlie_work/restart_intensity.py`, a root module. It imports `config`, `throttle_signatures`, `worker_fate` (`persisted_failure`) and the window readers from `dispatch_selection` and `no_op_checkpoint`. It never imports `workflow`.
- `src/charlie_work/rework_launch/` (`model.py`, `decide.py`, `facts.py`), a root package. It imports `restart_intensity` only. It has no `ports.py`: every name the suite patches on `charlie_work.workflow` stays in the caller.
- `src/charlie_work/dispatch_exclusions.py`, a root module for the fresh-side scan (`dispatch_selection.py` is 738 lines against the 800 cap).

None can live under `orchestration/`: every top-level def there is installed as an `OrchestratorApp` method (`workflow_delegation._routable_defs`) and would move the pinned member surface (tests/test_workflow_delegation_l00.py:60, baseline 132). For the same reason no new top-level def is added to any orchestration module; helpers in `_dispatch_rework_impl` are nested or inline.

### 6.2 Interface: Restart intensity

```python
# src/charlie_work/restart_intensity.py
class Moment(StrEnum):
    BEFORE_NEXT_ATTEMPT = "before_next_attempt"  # the attempt being judged is not in the tally (dispatch pre-check)
    AFTER_THIS_ATTEMPT = "after_this_attempt"    # the caller already added its stamp (sweep, launch recorder)

class Cap(StrEnum):
    DETERMINISTIC = "deterministic"              # failure kind escalates on first sight
    REDISPATCH = "redispatch"
    NO_OP = "no_op"                              # redispatches minus deaths
    WORKER_DEATH_LOOP = "worker_death_loop"      # deaths paired against redispatches
    BLOCKED_ENVIRONMENT = "blocked_environment"

class Remedy(StrEnum):
    REAP_FOREIGN_WRITER = "reap_foreign_writer"
    SALVAGE_STRANDED_COMMITS = "salvage_stranded_commits"

@dataclass(frozen=True)
class RestartCaps:
    max_auto_redispatch: int
    max_foreign_writer_reaps: int
    window_minutes: int

@dataclass(frozen=True)
class RestartHistory:
    """The attempt lists one site is counting. BEFORE sites get all four from
    read_restart_history (windowed; only the first two are floored by the no-op
    checkpoint). AFTER sites build it from the lists they have just stamped; for
    the sweep's restore that means worker_death_at is whatever the site counts today."""
    redispatch_at: tuple[str, ...] = ()
    worker_death_at: tuple[str, ...] = ()
    blocked_environment_at: tuple[str, ...] = ()
    foreign_writer_reaps: tuple[str, ...] = ()
    last_death_was_throttle: bool = False        # persisted_failure(entry).is_throttle

@dataclass(frozen=True)
class Exhausted:
    cap: Cap
    reason_class: str              # "mechanical" | "judgment"
    count: int                     # the tally that tripped, as the site counted it
    remedy: Remedy | None = None   # worth trying before the Escalation

def restart_caps(watchdog: WatchdogConfig) -> RestartCaps: ...
def read_restart_history(entry: object, *, window_minutes: int) -> RestartHistory | None:
    """None when the State cache value is not a mapping. Never raises on corrupt lists."""
def over_cap(count: int, cap: int, *, moment: Moment) -> bool:
    """AFTER: count > cap. BEFORE: count + 1 > cap (today's >=)."""
def judge_blocked_environment(history: RestartHistory, caps: RestartCaps, *, moment: Moment) -> Exhausted | None: ...
def judge_stall(history: RestartHistory, caps: RestartCaps, *, moment: Moment,
                death_kind: str | None = None) -> Exhausted | None: ...
def judge_redispatch(attempt_count: int, caps: RestartCaps, *, moment: Moment = Moment.AFTER_THIS_ATTEMPT,
                     failure_kind: str | None = None, throttle_exempt: bool = False) -> Exhausted | None: ...
```

`Exhausted` deliberately carries no reason string. Each `_escalate_issue` site branches on `verdict.cap` and passes the literal it passes today, which is the shape the escalation-reason guard already resolves (compare effects_rework.py:318-323).

### 6.3 Interface: Rework launch decision

```python
# src/charlie_work/rework_launch/
@dataclass(frozen=True)
class Launch:        why: LaunchWhy   # NO_REVIEWED_HEAD | HEAD_UNCHANGED | SYNC_MERGE_ONLY | STILL_CONFLICTING | FOREIGN_WRITER_REAPED
@dataclass(frozen=True)
class Wait:          why: WaitWhy     # LIVE_HEAD_UNKNOWN | PATCH_IDENTITY_UNKNOWN
@dataclass(frozen=True)
class RouteToReview: why: RouteWhy    # REWORK_ALREADY_PUSHED | STRANDED_COMMITS_SALVAGED
@dataclass(frozen=True)
class Escalate:      exhausted: Exhausted
@dataclass(frozen=True)
class TryRemedy:
    remedy: Remedy
    on_success: Launch | RouteToReview
    fallback: Escalate

Settled = Launch | Wait | RouteToReview | Escalate
ReworkDecision = Settled | TryRemedy

@dataclass(frozen=True)
class ReworkFacts:
    issue_number: int
    pr_number: int
    branch: str                       # PR headRefName, "" when absent
    reviewed_head_sha: str | None     # State cache prs[n].reviewed_head_sha
    reviewed_patch_id: str | None     # State cache prs[n].reviewed_patch_id
    live_head_sha: str | None         # pr_list headRefOid
    history: RestartHistory | None

def read_rework_facts(snapshot: Mapping[str, Any], issue_number: int,
                      pr_data: Mapping[str, Any], caps: RestartCaps) -> ReworkFacts: ...

def decide_rework_launch(facts: ReworkFacts, caps: RestartCaps, *,
                         live_patch_id: Callable[[], str],      # "" when the diff is unavailable
                         conflict_blocked: Callable[[], bool]) -> ReworkDecision:
    """Total; never raises. Calls each thunk at most once and only when no earlier rule decided."""

def classify(snapshot: Mapping[str, Any], issue_number: int, pr_data: Mapping[str, Any],
             caps: RestartCaps, *, live_patch_id: Callable[[], str],
             conflict_blocked: Callable[[], bool]) -> ReworkDecision:
    """The entry both callers use: decide_rework_launch(read_rework_facts(...), ...)."""

def settle(decision: ReworkDecision, remedy_succeeded: bool | None = None) -> Settled:
    """TryRemedy: True gives on_success; False or None (not tried, which is the dry-run) gives fallback."""

@dataclass(frozen=True)
class ReworkBuckets:                  # candidate order preserved; the seven lists the live caller keeps (the dry-run keeps six, all but salvaged_to_review)
    launch: tuple[int, ...]
    head_indeterminate: tuple[int, ...]
    routed_to_review: tuple[int, ...]
    salvaged_to_review: tuple[int, ...]
    no_op_rework_escalated: tuple[int, ...]
    worker_death_escalated: tuple[int, ...]
    blocked_environment_escalated: tuple[int, ...]

def bucket(settled: Iterable[tuple[int, Settled]]) -> ReworkBuckets: ...
```

Fresh side, the only extraction:

```python
# src/charlie_work/dispatch_exclusions.py
@dataclass(frozen=True)
class StateCacheExclusions:
    live_dispatched: frozenset[int]   # unstale claim, or dispatched with a live Worker or an open PR
    dispatch_blocked: frozenset[int]  # escalated in the State cache, or dispatch_failed past the cap

def scan_state_cache_exclusions(issues: Mapping[str, Any], *, open_pr_issues: Collection[int],
    live_worker_issues: Collection[int], worker_alive: Callable[[Mapping[str, Any]], bool],
    claim_stale: Callable[[Any], bool], recent_failed_attempts: Callable[[Mapping[str, Any]], Sequence[str]],
    max_auto_redispatch: int) -> StateCacheExclusions: ...
```

### 6.4 What is hidden

- Whether a site compares with `>` or `>=`. Callers name their moment.
- The no-op arithmetic (redispatches minus deaths, floored at zero) and the paired death count (the smaller of the two histories, #1784).
- The throttle exemption in both forms (the persisted stamp before an attempt, the kind of the death in hand after one) and that deterministic kinds escalate on first sight, judgment over mechanical.
- Precedence per moment: no-op before death loop at BEFORE, death loop before no-op at AFTER. This is today's behaviour, pinned, not unified.
- Which remedy guards which cap, the reap budget, that a reap needs a branch name, and what a successful remedy turns the decision into.
- The order of the per-PR rules: blocked-environment cap, no reviewed head, no live head, unchanged head with the stall caps, moved head with patch identity, then the conflict probe.
- When the PR diff and the `pr_view` conflict fallback are worth fetching.
- What a dry-run does about a remedy: nothing. `settle(decision)` is the fallback.
- That an absent issue entry reads as an empty history and a non-mapping entry skips the cap checks (today's `isinstance` guards at :484 and :600).

### 6.5 Call sites before and after

**Dry-run, state_dispatch_rework.py:261-336.** Before: a 76-line hand-written loop appending to six `dry_*` lists. After:

```python
caps = restart_caps(self.config.watchdog)

def _decide(snapshot, issue):          # nested def: not installed as an OrchestratorApp member
    n = int(issue["number"]); pr_data = pr_by_issue[n]; pr_number = int(pr_data["number"])
    def _live_patch_id() -> str:
        diff = self.gh.pr_diff(pr_number)
        return _wf._calculate_patch_id(diff) if diff else ""
    return rework_launch.classify(snapshot, n, pr_data, caps, live_patch_id=_live_patch_id,
        conflict_blocked=lambda: self._rework_candidate_conflict_blocked(pr_data, pr_number))

dry = rework_launch.bucket(
    (int(i["number"]), rework_launch.settle(_decide(dry_head_check_state, i))) for i in dry_candidates)
# the six dry_* names are assigned from `dry`; everything from :338 down is unchanged,
# including the #2051 filter and the rescue read, which keep using dry_head_check_state
```

**Live, state_dispatch_rework.py:467-681.** Before: the same rules over 215 lines with the reap and the Salvage push inside. After:

```python
settled = []
for issue in candidates:               # strictly per candidate: decide, remedy, settle
    n = int(issue["number"]); pr_data = pr_by_issue[n]
    decision = _decide(head_check_state, issue)
    if isinstance(decision, TryRemedy):
        if decision.remedy is Remedy.REAP_FOREIGN_WRITER:
            # today's lines 508-558 in place: worktree path, marker read, _wf._reap_idle_foreign_writer,
            # then under _wf.state_lock: stamp_pre_claim_reap(blocked_environment_count=
            # decision.fallback.exhausted.count), the Event with its "# event-consumer:" comment, save_state.
            ok = ...                   # False when there is no marker or the reap declines
        else:
            ok = self._salvage_rework_stranded_commits(
                n, pr_data, head_check_state.get("issues", {}).get(str(n), {}))
        decision = rework_launch.settle(decision, ok)
    settled.append((n, decision))
part = rework_launch.bucket(settled)
# the seven existing lists are assigned from `part`; :683 onward is unchanged
```

The decision returns `TryRemedy` or `Escalate` before either thunk runs, so GitHub reads and effects interleave per candidate exactly as today.

**Sweep restore, effects_rework.py:291-324.** The inline `death_loop` / `no_op_loop` arithmetic becomes one `judge_stall(RestartHistory(redispatch_at=..., worker_death_at=...), caps, moment=AFTER_THIS_ATTEMPT, death_kind=failure_kind)`. The stamping at :258-264, the death credit at :284-289 and the locals they need stay. The reason is still chosen by three literal assignments, now keyed on `verdict.cap`.

## 7. Dependency strategy

No new port and no new seam. Each new module has one implementation and is a pure function over values.

- **State cache.** Passed in as facts. The callers load the snapshot as today (`_wf.load_state_locked` at :254 and :457) and hand the mapping to `classify`. All writes stay in the callers with the primitives they use now, so atomic writes, merge-update and the dual Event write are untouched.
- **GitHub.** The `pr_list` row is a fact. The two lazy reads are zero-argument callables built by the caller over `self.gh` (FakeGitHub in tests), the same pattern `record_failed_launch` uses for `try_reap`.
- **git and processes.** None inside the new modules. The Salvage push stays behind `_salvage_rework_stranded_commits` (orchestration/state_rework_review.py:144), which resolves `_wf.salvage_push_stranded_commits`. The reap stays in `_dispatch_rework_impl` and resolves `_wf._reap_idle_foreign_writer`. The live-Worker deferral stays the shared post-filter because `_record_cap_escalation_deferrals` needs the `IssueWorkerLiveness` verdict per issue (live_worker_deferral.py:226).
- **Clock.** The decide functions read no clock. `read_restart_history` wraps the existing readers, which read the wall clock. That is kept. No `now` parameter is added in this round, so no default can drift to the Host port clock (`FakeClock` would empty or fill every window in tests that seed wall-clock stamps).
- **Filesystem.** The worktree marker read stays with the reap.
- **Config.** `restart_caps(config.watchdog)` reads three fields into a frozen value. No label string appears in the new modules.

## 8. Testing

### 8.1 Characterization first (tests only, before any src change)

- `tests/test_rework_launch_parity.py` with builders in `tests/_rework_launch_facts.py` (the zero cross-test-import rule forbids importing from `test_*` files). One row per outcome, run through `app.dispatch_rework()` once dry and once live on identical seeded state, asserting the same report bucket. Three known disagreements are written down as expected values: a reapable idle writer, salvageable stranded commits, and a head-moved PR that `review()` refuses (dry-run says `routed_to_review`, live says `review_blocked_retry`).
- Same file: FakeGitHub call counts pin the lazy reads in both modes; the ordered Event kinds of a multi-candidate live pass and, from the FakeGitHub call log, that each escalation's `save_state` precedes its label write; the exact key set of the dry-run result dict and of each live exit's result dict.
- `tests/test_fleet_launch_lock_scope.py`: its dry-run probe for rework is `issue_view` only (:378). Add `pr_diff` and `pr_view` probes so the fleet launch lock being held across classification reads fails loudly.
- `tests/test_restart_intensity_sites.py` (new file; tests/test_charlie_work_dispatch_rework_caps.py is 1199 lines against a 1200 mark). Boundary rows at count = cap - 1, cap, cap + 1 through today's entry points for every site in the section 2 table, plus one named case per divergence: precedence when both tallies are over the cap; the raw death tally in the restore; the throttle arm persisting the windowed death list; the production sequence launch, death, restore, next dispatch recording which stamps each step adds; the launch-success cap firing with a live Worker; `redispatch_verdict` comparing on a throttle death; the pre-review route not persisting its comparison stamp; the two clocks in the restore's stamps; `max_auto_redispatch = 0`; and a one-line pin that the two throttle-kind sets are equal.

### 8.2 Tests at the new interface

- `tests/test_restart_intensity.py`: table tests with no app, no `tmp_path`, no patches. The property `over_cap(n, cap, BEFORE) == over_cap(n + 1, cap, AFTER)` for all n and cap including 0. Rows for each judge at both moments. A differential test over generated entries comparing `read_restart_history` with the four `_windowed_*` readers and the judges at BEFORE with a frozen copy of today's inline expressions.
- `tests/test_rework_launch_decide.py`: one row per outcome over hand-built `ReworkFacts`. Laziness is asserted with thunks that raise. `settle` rows for True, False and None. `bucket` rows including order.
- `tests/test_rework_launch_facts.py`: non-mapping issue entry, absent entry, corrupt stamp lists, missing PR entry, empty `headRefName`.
- `tests/test_dispatch_exclusions.py`: one row per `status` arm.

### 8.3 Existing tests and patch sites

- **Keep intercepting, no test change** (the effect code does not move): `charlie_work.workflow._reap_idle_foreign_writer` (tests/test_charlie_work_dispatch_rework_worktree.py:484, :584; tests/test_worker_launch_outcome.py:274, :385, :415; tests/test_worker_launch_failures.py:194); `charlie_work.workflow._try_reap_blocked_foreign_writer` (nine dotted patch sites, for example tests/test_worker_launch_outcome.py:182 and tests/test_charlie_work_dispatch_recovery.py:431); `salvage_push_stranded_commits` on the workflow module (tests/test_salvage_dry_run_1418.py:396); `workflow_module.utc_now` (tests/test_charlie_work_dispatch_rework_caps.py:966, the claim block is untouched). These existing tests are the late-binding pins. The dry-run test file patches nothing on `workflow`.
- **Unchanged guards:** tests/test_fleet_launch_lock_scope.py module paths (:55-56); the writer guard (still exactly 4); tests/test_dead_rework_exemption_guard.py; the direct call of `record_failed_launch` at tests/test_worker_launch_failures.py:457 (signature unchanged).
- **Retired, in one step that needs the operator** (13 leaves): the four dry-run mirrors in tests/test_charlie_work_dispatch_dryrun.py (:111, :326, :423, :538); five head and patch-identity cases in tests/test_charlie_work_dispatch_rework_routing.py (:152, :184, :234, :442, :477); four cap-arithmetic cases in tests/test_charlie_work_dispatch_rework_caps.py (:222, :282, :337, :419; :222 and :282 also assert the escalation write end to end). Each must have a table row first. Reusing a leaf name on a rewritten test would pass the collect-only gate mechanically and is not allowed here; the honest route is the Escape hatch label.
- **Kept end to end:** dry-run :34 and :193; routing :29, :96, :289, :358; caps :42, :99, :167 (with :1118, the end-to-end pins of the no-op escalation write), :511, :607, :732, :887, :1118, :1181. Caps :813 and :846 exercise the Rework cap, a different concept, and are untouched.

## 9. Migration plan

One Worker, one issue, one PR per step. Steps on `state_dispatch_rework.py` should run as a Dependency gate chain.

0. **Tighten two write-gate baselines.** Files: tests/baselines/write_gate/orchestration/state_dispatch_rework.py.count (36 to 20), dispatch_state.py.count (30 to 25). Behaviour change: none. Gates: the ratchet only fails on actual above baseline, so this is what makes it guard the steps below.
1. **Pin dry-run versus live parity, effect order, result keys and lock scope.** Files: tests/test_rework_launch_parity.py, tests/_rework_launch_facts.py, tests/test_fleet_launch_lock_scope.py. Behaviour change: none. Gates: collect-only gate (additions pass).
2. **Pin Restart intensity at every site.** Files: tests/test_restart_intensity_sites.py. Behaviour change: none. If a pinned case contradicts section 2 (the double stamp in particular), the Worker reports it and stops.
3. **Add `restart_intensity`; the sweep's two pure verdicts are its first callers.** `escalation_class` and `EscalationClass` move verbatim from decide_dead_sessions.py:42-62 and are re-exported there. `redispatch_verdict` keeps its own stamp logic and its `reason` and delegates the comparison to `judge_redispatch` (with `throttle_exempt=False`, preserving the pinned quirk). `decide_redispatch_cap` compares through `over_cap`. Files: src/charlie_work/restart_intensity.py, dead_worker_sweep/decide_dead_sessions.py, dead_worker_sweep/decide_redispatch.py, tests/test_restart_intensity.py. Behaviour change: none. Gates: dormant-module guard (importer in the same PR); AST-equivalence gate covers the verbatim move; the `expr:plan.reason` allowlist entry stays valid.
4. **Add `rework_launch`; adopt it in the dry-run copy.** Replace :261-336. Files: src/charlie_work/rework_launch/{__init__,model,decide,facts}.py, orchestration/state_dispatch_rework.py, tests/test_rework_launch_decide.py, tests/test_rework_launch_facts.py. Behaviour change: none. Gates: declared rewrite (AST gate advisory; steps 1 and 2 are the cover). The file goes from 1625 to about 1575 lines, at or below 1600, so run scripts/refresh_file_size_ratchet.py and commit the mark lowered from 1800 to 1600 in this PR. Write-gate count stays 20. `rework_launch` must not import `charlie_work.workflow` at module scope.
5. **Adopt in the live copy; reap and Salvage become TryRemedy requests.** Replace :467-681 with the loop in 6.5. The reap block stays in this file, inline or as a nested closure, never a top-level def. Files: orchestration/state_dispatch_rework.py. Behaviour change: none. Gates: declared rewrite; write-gate count stays 20 (the two raw calls in the reap block are kept); expected size about 1430 to 1450 lines, so the 1600 mark holds unless the file reaches 1400, in which case the refresh script lowers it. Review the PR side by side against old lines 508-560.
6. **Retire the 13 mirrored tests.** Files: the three test files in 8.3, tests/test_rework_launch_parity.py (restated as "the dry-run reports `settle(decision)`"). Behaviour change: none. Gates: collect-only gate fails on removals; this step needs the operator's `collect-gate-exempt` label. Without it the step is skipped and the old tests stay.
7. **Sweep restore and pre-review route ask `restart_intensity`.** effects_rework.py:291-324 uses `judge_stall`; :619-621 uses `judge_redispatch(..., throttle_exempt=throttle_exempt)`. Stamps, the death credit, the exemption call order, Events and label edges are untouched; reasons stay literal. Repoint the sweep's `escalation_class` imports and delete the step 3 re-export. Files: dead_worker_sweep/effects_rework.py, decide_dead_sessions.py, decide_dead_sessions_plan.py, tests/test_dws_dead_sessions_decision.py (import only). Behaviour change: none. Gates: declared rewrite in a wave-B area; effects_rework.py has no write-gate baseline, so only pure calls may be added; writer guard still 4.
8. **Launch recorder and launch-success cap ask `restart_intensity`.** worker_launch_outcome.py:399 uses `judge_blocked_environment` and calls `reap_blocked_foreign_writer_at_cap` only when `Exhausted.remedy` is set (that helper keeps its own `max_reaps` check for now); :526 and state_dispatch_rework.py:1427 use `judge_redispatch`. Files: worker_launch_outcome.py, orchestration/state_dispatch_rework.py. Behaviour change: none. Gates: `record_failed_launch` signature unchanged; the `entry["blocked_environment_at"]` assignment stays before the verdict; writer guard still 4.
9. **Extract the fresh State cache exclusion scan.** Both forks call `scan_state_cache_exclusions`: the live fork where the scan sits today, inside the lock block opened at dispatch_state.py:713 (not the claim block at :924; the dependency gate's GitHub calls at :918 stay between them), the dry-run fork at :343. The dry-run reads only `.live_dispatched`. `_recent_dispatch_failed_attempts` is passed in from `_wf` (workflow.py is 5396 lines against 5400, so nothing moves out of or into it). Files: src/charlie_work/dispatch_exclusions.py, orchestration/dispatch_state.py, tests/test_dispatch_exclusions.py, one parity row per exclusion arm in a new tests/test_dispatch_exclusions_parity.py with the `dispatch_blocked` arm as an expected mismatch. Behaviour change: none. Gates: dispatch_state.py drops from 1747 to about 1715 and still maps to its 1800 mark, so no baseline edit; write-gate count stays 25.
10. **BEHAVIOUR CHANGE: the fresh dry-run excludes issues the State cache marks dispatch-blocked.** The filter at dispatch_state.py:387-395 gains the sixth exclusion. Files: orchestration/dispatch_state.py, tests/test_dispatch_exclusions_parity.py. Behaviour change: `dispatch --dry-run` stops reporting "would dispatch" for an issue that is `escalated` in the State cache or `dispatch_failed` past the cap in the window. Live dispatch is unchanged. If this step is declined, step 9 alone is not worth landing.
11. **Optional: move the window readers into `restart_intensity`.** Verbatim move of the four `_windowed_*` readers this design uses, `_paired_death_count` and the checkpoint helpers; `dispatch_selection` and `workflow` keep re-exporting them. No clock change. Files: restart_intensity.py, dispatch_selection.py, no_op_checkpoint.py, workflow.py (re-export source only, line-neutral), tests/test_dispatch_selection_split.py (:200 and :342-343 pin where the names are defined). Behaviour change: none. Gates: AST-equivalence gate for the verbatim moves; workflow.py has four lines of headroom.

## 10. Invariants and decision records touched

- **CLAUDE.md.** Every new type is a frozen dataclass or a `StrEnum`. No JSON write is added or moved; the reap's State cache write keeps its lock, `append_event(..., state_path=...)` and `save_state`. State stays in labels plus the State cache. No label string appears in the new modules. No Adapter is touched and nothing blocks on a Worker. The reap and Salvage results stay values (`bool`), not exceptions. Runner allocation and `EXIT_RESTART_REQUESTED` are not involved.
- **Ordering constraints preserved by not moving them.** The `dispatch_pending` claim under one state lock with its re-filter (state_dispatch_rework.py:970-1010); `save_state` before each label write in the escalation blocks (:811-812, :883-884, :926-927) and at launch success (:1443-1445, :1458-1459); the fleet launch lock taken at :209, released before dry-run classification at :247 and after launch at :1344.
- **ADRs 0001 to 0010.** None is contradicted. ADR-0001 (labels authoritative, merge-update, the cache never leads) and ADR-0005 (one Event path) are the two the reap code must keep honouring, and it is not edited beyond where its count comes from.
- **CONTEXT.md.** No addition is required to land steps 0 to 10. "Remedy" and "attempt history" appear only as code names. Whether "Restart intensity has one owner" deserves an ADR is an operator question.
- **Vocabulary note.** The code says "lane" for the dispatch steps (`_filter_cap_escalation_lanes_for_live_workers`), which CONTEXT.md reserves for a repo's share of a fleet pass. New code and tests here say "site", "outcome" or "branch".

## 11. Risks, and the strongest argument for leaving this alone

**Risks**

- A divergence is normalised by accident. `judge_stall` must reproduce a different precedence at each moment, and the sweep caller passes a death list whose meaning differs by arm. Step 2 is the only protection and must land, and be read by the operator, before step 3.
- Step 5 reorders effects. A Worker who batches "decide all, then remedy all" changes the order of GitHub reads and State cache writes. The parity file's call log and Event-order pins are what catch it.
- The Event payload count. `decision.fallback.exhausted.count` must equal today's `len(prior_blocked)` from the snapshot (:549). Step 1 pins the payload.
- A reason typo at an escalation site changes which Escalations auto-clear (unescalate_reset_fields.py:458-465). Reasons stay literal and the end-to-end escalation tests stay, but each adoption PR must be reviewed for it.
- Guards keyed on source shape: the `# event-consumer:` comment at :552, the writer guard's file list, the exemption guard's function names, tests that read function source. No emission site or writer moves, but tidying "while here" can break one.
- Two throttle predicates remain (`persisted_failure(...).is_throttle` at dispatch, `is_provider_throttle_failure` in the sweep). The equality pin turns a future divergence into a failure, not a silent change.
- Between steps 4 and 5 the dry-run uses the new decision and the live path the old copy. A fix landed on the live copy in that window fails the parity test and must be ported into `decide` before step 5.
- `_dispatch_rework_impl` stays long (about 1,350 lines after step 5) and still mixes effects. Restart intensity gets one owner for the rule, not for reading (until step 11) or recording.

**The strongest argument for leaving this alone** (the verification pass's counterargument, unsoftened). The live path has been hardened issue by issue (the comments cite roughly 80 distinct issue numbers inside these two functions) and its correctness depends on orderings a decision table does not express: claim atomic with selection under one lock, `save_state` before label writes, fleet launch lock scope, snapshot-then-recheck. The drift that exists only affects the dry-run report, which no automated consumer acts on. A careful maintainer could reasonably say: the dry-run copy is a display path, the incremental extractions already under way (the worker launch permit for #2041 and #2055, `worker_launch_outcome` for #3098 to #3100, `dispatch_empty_pass` for #3139, `dispatch_selection` shared by both branches) are the right pace, and a rewrite of the busiest 3200 lines in the repo with about 15k lines of end-to-end tests pinned through `OrchestratorApp` risks a double-dispatch or a stranded claim for a gain that is mostly about a preview. Also, because reap and Salvage results feed the classification, the "requested actions" design needs a second decide step after the effect, which adds a concept the current straight-line code does not need.

What this design answers and what it does not: it rewrites about 290 lines of classification, not 3200, and leaves every ordering named above untouched. `TryRemedy` carries both outcomes, so no second decide pass is added, at the price of freezing "a reaped candidate launches without head checks" into a type. It does not dispute that the visible gain on the dispatch side is mostly the dry-run report. The gain on the sweep side is real but modest: one comparison owner where there are 15 comparisons.

## 12. Open questions for the operator

1. **Collect-only gate.** For the 13 tests in step 6 that are replaced by table rows, will you apply the `collect-gate-exempt` Escape hatch label, or must every removed leaf stay as a real test?
2. **Double stamp.** A launch and the later death of that Worker each stamp `redispatch_at`. Is that intended? It decides which cap trips first on pure death cycles (the launch-success cap at :1427 with a live Worker, reason `redispatch_cap_exceeded`). Preserve, or count once per cycle in a later named step?
3. **Precedence.** When both tallies are exhausted, dispatch reports the no-op cap and the sweep reports the death loop. Which order should the owner use, and is changing either side wanted?
4. **Death tally.** Should the sweep's restore compare raw or windowed deaths? Is the throttle arm persisting the windowed list (effects_rework.py:287, :375) a bug to fix separately?
5. **Throttle at the no-open-PR reclaim.** `redispatch_verdict` can escalate on a throttle death when the stored history is already over the cap. Keep or change?
6. **Pre-review route.** Should it persist the stamp it uses for its cap comparison?
7. **Window clock.** Keep the wall clock for Restart intensity windows, or move to the Host port clock in a named step with its own behaviour note?
8. **`max_auto_redispatch = 0`.** Through the `>=` pre-check at :489 it escalates every Rework candidate as `dispatch_blocked_environment`. Is that the intended meaning of zero?
9. **Fresh dry-run.** Approve step 10? Should the dry-run also pass the operator-claim set to `_is_dispatchable` (:390), in this round or a separate issue?
10. **Follow-up scope.** Is collapsing the three cap escalation write blocks and the repeated result dicts into an apply step wanted later, or does the work stop at classification plus remedy requests?
11. **Write-gate baselines.** Approve step 0 (36 to 20 and 30 to 25) before anything else starts?
12. **Vocabulary and records.** Should "remedy" enter CONTEXT.md, and does one owner for Restart intensity warrant an ADR?
13. **Sequencing.** These are the two busiest files for concurrent Worker PRs. Land steps 4 and 5 back to back with other Rework dispatch work held by the Dependency gate, or interleave small PRs?
