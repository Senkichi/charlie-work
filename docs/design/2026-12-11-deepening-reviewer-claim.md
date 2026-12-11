# Reviewer claim: one owner for the claim policy, one apply phase for both dispatchers

## 1. Status

**Status:** Approved by the Operator on 2026-12-11, as amended by the [decision register](2026-12-11-deepening-decisions/reviewer-claim.md). Where this document and the register differ, the register wins. The migration plan is filed as issues: see [the step list](2026-12-11-deepening-decisions/steps.md#review-claim), which also says which steps an earlier defect fix already delivered, which were dropped and which sit behind a gate. Steps 14 and 15 landed as defect fixes, step 16 is dropped and step 17 was replaced by additive Event keys; steps 4 onward sit behind a gate; the ADR is number 0015.

No tracking issue exists. Issue numbers below are ones already cited in the code or in open issues.

## 2. Problem

A PR head holds a claim on a Reviewer. The claim is about fifteen keys on the PR record in
`state.json`: `review_dispatch_status` (pending, dispatched, failed, completed, or absent),
three timestamps, `reviewer_pid` and its start time, `review_dispatch_attempt_count` and its
`_last_head` baseline, three streak counters, two summary-posted flags, `review_dispatch_error`,
the effort arm and turn cap, and the `review_reaped_for` compare-and-set key. Nothing owns it.
Every participant writes it with a dict literal, and a maintainer has to carry in their head
which keys each transition nulls, when an attempt is refunded versus burned, which streak resets
on which event, that the attempt count resets only on a new head, and which of two timeouts
applies.

Evidence, all read in this session:

- **16 literal writes of `"review_dispatch_status":` in 6 modules** (grep census): stalled_review_reap.py 6, workflow.py 4, orchestration/local_lanes.py 3, verdict_rules.py 1, state.py 1, review_provider_outage.py 1.
- **The refund rule is retyped six times.** "Release the claim, decrement the attempt count if positive" appears at `workflow.py:5197-5201`, `orchestration/local_lanes.py:1029-1033`, `stalled_review_reap.py:702-705` and `:878-881`, `orchestration/misc_review_verdicts.py:180-184`, and `review_provider_outage.py:136-139`. The only shared piece is `state.without_review_dispatch_claim` (`state.py:485-500`), which has 12 call sites in 7 modules.
- **The predicates exist three times.** `dispatch_selection._is_review_dispatchable` (`dispatch_selection.py:547-632`) applies the 5 minute timeout to pending and failed claims and the 15 minute backstop (`state.py:93`, `:105`, issue #571) to a dead dispatched claim. The sweep's Sidecar-less branches (`stalled_review_reap.py:959-998`, `:999-1050`) use 5 minutes for both and honour `fresh_sidecar_pr_keys` (#2162). `orchestration/state_review_reap.py:31-97` restates the sweep for `reap-reviews --dry-run` and its docstring says it "mirrors the sweep's state-level predicates". The Local path redeclares the 5 minute constant (`local_lanes.py:96`).
- **The #1351 rule is open-coded twice.** `workflow.py:3826-3848` and `:3968-3998` explain why an unconditional reset made the attempt cap "silently inert"; `_local_build_packet` repeats the rule.
- **The claim / launch / settle phase exists twice.** PR path: pending literal with 14 keys including `issue_number` (`workflow.py:4934-4953`), the `review_dispatch_claim` Event, a launch loop through `self.host.launch.launch`, then dispatched / failed / refund settle and the quota consequence (`workflow.py:5150-5278`). Local path: the same literal with 13 keys (`local_lanes.py:887-902`), the same 16-keyword launch call (`:941-959`), the same tail check (`:960-976`), the same settle (`:993-1033`). The Local docstring says it "Mirrors `dispatch_reviews`" (`local_lanes.py:738-743`).

The two copies have drifted, and the drift is not tested anywhere:

1. **Quota consequence.** The PR path arms the per-repo reviewer-quota backoff, writes the Quota ledger and emits `review_quota_exhausted` inside the settle lock (`workflow.py:5203-5252`). The Local path only writes the Quota ledger, at the moment of the hit, outside any lock (`local_lanes.py:970-975`, `role_selection.py:531-550`, whose docstring says "The local review lane has no `reviewer_quota` gate"). Open issue #2089 tracks this. ADR-0009 describes `dispatch_reviews` only.
2. **Eligibility.** The Local scan (`local_lanes.py:759-793`) has no turn-limit miss block, no `max_local_review_processes` cap, counts in-flight from claim fields rather than live Reviewers, never applies the 15 minute backstop, and holds a failed claim with no `failed_at` forever. The shared read-only selection `_select_review_dispatch_candidates` (`dispatch_selection.py:635-738`) exists but only the PR path calls it.
3. **Events.** The PR path emits `review_dispatch` every pass, including with nothing selected, with `launched`, `failed`, `quota_hit`, round kinds, interdiff counts and fleet fields (`workflow.py:5254-5278`). The Local path emits `{pr_numbers, local}` only when something launched (`local_lanes.py:1034-1042`). `dashboard/rollup_derive.py:139-149` builds `review_samples` from `launched`, `failed` and `quota_hit`, so a Local launch is read as zero launches today. This was confirmed by reading, not by a failing test.
4. **Cap Escalation.** The PR path writes a failed claim through `pr_extra` (`workflow.py:4740-4758`); the Local path writes `status: escalated` and no failed claim (`local_lanes.py:795-832`), and only reaches records that are not in flight, past cooldown, without a Verdict, and with a prompt.

Test surface that freezes the on-disk shape: 49 test files reference `review_dispatch_status`, 66 mention `dispatch_reviews`, and there are 50 patch sites on `charlie_work.workflow.launch_claude_worker`.

## 3. What already exists

- **Selection is already extracted.** `_select_review_dispatch_candidates` and `_is_review_dispatchable` in `dispatch_selection.py` are read-only over a candidate list (issue #617). The Local path should reuse them, not get a third copy.
- **The reviewer launch Host port** (`host/launch.py:45` `ReviewLauncher`, `:228` `RealReviewLauncher`, `host/fakes.py:139` `FakeReviewLauncher`) with ADR-0009's never-raises contract.
- **The fleet Reviewer cap convention** checked by `tests/test_review_fleet_gate_guard.py` (decorator plus `fleet_review_lock_deferral` plus `read_fleet_review_cap` at every launch site, issue #2084).
- **Exemplars to copy:** `merge_path/` (gather, pure decide over frozen facts, apply shell), `worker_fate.resolve_fate` (pure resolver over an evidence value), `verdict_recording.VerdictDifferences` (path differences as one frozen input, already used by the Local path at `local_lanes.py:99`), and `tests/test_verdict_parity.py` (two-path parity table with declared differences).
- **Closed issues whose rules this design must keep:** #571 (15 minute backstop), #583 (throttled death after substantial work stays counted), #1069 (unreadable-log streak), #1351 (new-head reset), #1439 (turn-limit miss streak), #1808 (provider API error streak), #2103 (deploy interruption refunds), #2110 (`review_reaped_for` key), #2162 (fresh Sidecar).

## 4. Goals and non-goals

**Goals**

- One module owns the claim policy: burn or refund, streak resets, the #1351 rule, the per-stage null sets, the two timeouts, and the claimable / would-reap / cap-reached predicates. Callers pass the facts that vary (instant, error text, death cause, liveness) as data.
- One apply phase for Reviewer dispatch, called by both dispatchers, with every path difference named in one frozen value.
- The Local path reuses the existing read-only selection.
- No on-disk field name changes. Every behaviour change is its own named, declinable step.

**Non-goals**

- Deciding #2089. The Local quota consequence becomes an explicit input, unchanged.
- Merging the two reap sweeps, sharing the two cap Escalation blocks, or redesigning the dead-Reviewer classification.
- Typing the reviewer launch request (the harness plus 16 keywords). That is a neighbouring candidate; this design puts the call in one place so that change becomes a one-file edit.
- Retiring the 12 plain releases through `state.without_review_dispatch_claim`. It stays as the primitive.

## 5. Designs considered

**Minimal (one `Cause` enum, `settle`, `standing`, `dispatch_reviewers`).** Smallest interface: one enum of fourteen causes, one standing value, one shell. Best at deletion-test depth on paper. Not chosen: `Cause` carries optional `at`, `head` and `limits` that only some members need, so it is an untyped tagged union; it deletes `without_review_dispatch_claim` in step 5 while 12 callers remain, which leaves the tree red until step 9; it extracts the shell on the PR path first; it bundles three Local behaviour changes into one step; its `standing` takes a config object where the existing predicate and its tests take two ints. Grafted: the name `claimable`, the AST field-ownership guard with a shrink-only allowlist, the three miss causes mapped onto `verdict_parsing.py:422-424`, the verbatim move of the turn-cap helpers, and the `CAP_EXHAUSTED` equivalence through `pr_extra`.

**Migration (nine named transitions, three predicates, `apply_review_dispatch`).** Safest order: refund first, Local path adopts the shell before the PR path, each Local behaviour change neutralised with `dataclasses.replace` and flipped in its own step. Chosen as the base. Fixed here: its `reap_preview` is never called by the sweep, so the duplication it claims to remove survives; it lacks the `sidecar_fresh` fact; it moves the Local Quota ledger write into the settle lock; its two Event payload callables leave the Event contract in the callers; it names a predicate `dispatchable`, which `CONTEXT.md` defines for issues.

**House (typed step values, `step_claim`, `run_reviewer_dispatch`, ports).** Best decision model: a closed union of frozen step values with required facts, `FactNotGathered` instead of silent defaults, per-stage null sets as data, `sidecar_fresh`, pre-shell pins, `CONTEXT.md` first. Not chosen as the base because it reimplements `is_claim_stale` arithmetic (a second staleness mechanism, exactly where edge cases drift), adds `ReviewerDispatchPorts` that no patch site justifies, returns `WentStale | None` which cannot build the dry-run rows (`stale` and `would_reap` are separate columns), and rewrites end-to-end tests in the same PR as the sweep rewiring. Grafted: typed steps, `sidecar_fresh`, null sets as data, pre-shell pins, vocabulary first.

## 6. Recommended design

### Placement

A package at the package root, `src/charlie_work/reviewer_claim/`, in the `merge_path/` style:

- `model.py`: frozen types. Imports only the standard library and `state` (for the two timeout constants).
- `decide.py`: pure step function and predicates. Imports `model` and `state.is_claim_stale`, `state.without_review_dispatch_claim`. No clock read of its own, no I/O.
- `apply.py`: the apply shell. Imported explicitly, never through `__init__`.
- `__init__.py`: re-exports `model` and `decide` only.

Not under `orchestration/`: every top-level def there is installed on `OrchestratorApp` and the member surface is pinned. Import direction: `reviewer_claim` imports `state`; `state` never imports `reviewer_claim`. `stalled_review_reap.py` may import `reviewer_claim` and still imports nothing from `workflow` (`tests/test_stalled_review_reap_split.py`). `apply.py` imports `stalled_review_reap` for the backoff writer, so `decide` must never import `apply`.

### Caller-visible interface

```python
# reviewer_claim/model.py
class ClaimStage(StrEnum):            # on-disk values of review_dispatch_status
    PENDING = "review_dispatch_pending"
    DISPATCHED = "review_dispatch_dispatched"
    FAILED = "review_dispatch_failed"
    COMPLETED = "review_dispatch_completed"

@dataclass(frozen=True)
class ClaimPolicy:                    # ints, matching _is_review_dispatchable's kwargs
    max_attempts: int = 3
    max_turn_limit_misses: int = 0    # 0 disables (#1439)
    max_log_unreadable: int = 0       # 0 disables (#1069)
    max_api_errors: int = 0           # 0: an API-error death is a plain death (#1808)
    @classmethod
    def from_config(cls, cfg: ReviewDispatchConfig) -> ClaimPolicy: ...

class DeathCause(StrEnum):            # values equal stalled_review_reap._ThrottleClassification
    NO_VERDICT = "not_throttled"
    THROTTLED = "throttled"
    LOG_UNREADABLE = "undetermined"
    PROVIDER_API_ERROR = "provider_api_error"

# Step values: what happened. Every fact a step needs is a required field.
@dataclass(frozen=True)
class Claimed: at: str; issue_number: int | None; effort_arm: str | None; effort_used: str | None; turn_cap: int
@dataclass(frozen=True)
class Launched: at: str; issue_number: int | None; pid: int; process_start_time: float | None
@dataclass(frozen=True)
class LaunchFailed: at: str; issue_number: int | None; error: str
@dataclass(frozen=True)
class LaunchAbandoned: ...            # quota tail, or not reached after one: release and refund
@dataclass(frozen=True)
class ReviewerDied: cause: DeathCause; failed_at: str      # failed_at = Sidecar started_at
@dataclass(frozen=True)
class DeployInterrupted: ...          # #2103: release, refund, streaks untouched
@dataclass(frozen=True)
class VerdictMissed: reason: str      # one of the three verdict_parsing REVIEW_MISS_* constants
@dataclass(frozen=True)
class WentStale: stage: Literal["pending", "dispatched", "unclaimed"]; failed_at: str
@dataclass(frozen=True)
class CapExhausted: at: str
@dataclass(frozen=True)
class VerdictRecorded: ...
@dataclass(frozen=True)
class PacketBuilt: head: str | None

ClaimStep = (Claimed | Launched | LaunchFailed | LaunchAbandoned | ReviewerDied
             | DeployInterrupted | VerdictMissed | WentStale | CapExhausted
             | VerdictRecorded | PacketBuilt)

@dataclass(frozen=True)
class ClaimChange:
    fields: Mapping[str, Any]         # exact keys to write; nothing else
    counted: bool                     # True: a failed claim stays and the attempt stays spent
    refunded: bool                    # True: attempt_count decremented (never below 0, never created)
    reason: str | None                # review_dispatch_stalled reason literal, when the step has one
    streak: int | None                # the streak value that Event reports
    def over(self, record: Mapping[str, Any]) -> dict[str, Any]: ...  # new dict, input untouched

@dataclass(frozen=True)
class ReapView:                       # one row of the claim-level reap view
    stage: Literal["pending", "dispatched"]
    claim_at: str | None
    stale: bool                       # independent of liveness
    would_reap: bool                  # what the Sidecar-less sweep branch will do
```

```python
# reviewer_claim/decide.py
def step(record: Mapping[str, Any], s: ClaimStep, policy: ClaimPolicy | None = None) -> ClaimChange:
    """The whole transition table. ReviewerDied needs policy (PolicyRequired otherwise)."""

def claimable(record: Mapping[str, Any], policy: ClaimPolicy, *, now: datetime | None,
              is_alive: Callable[[], bool]) -> bool:
    """Today's _is_review_dispatchable, in the same order: caps first, then stage.
    is_alive is called at most once, only for a DISPATCHED claim below both caps.
    Missing timestamp: claimable. Staleness via state.is_claim_stale (None now reads the clock port)."""

def reap_view(record: Mapping[str, Any], *, now: datetime | None, is_alive: Callable[[], bool],
              sidecar_fresh: bool = False) -> ReapView | None:
    """None for records with no pending or dispatched claim. Missing timestamp: not stale.
    is_alive is called only for DISPATCHED. sidecar_fresh (#2162) suppresses would_reap."""

def cap_reached(record: Mapping[str, Any], policy: ClaimPolicy) -> str | None:
    """'max_consecutive_turn_limit_misses_exceeded' wins over 'max_review_dispatch_attempts_exceeded'."""

def reap_key(record: Mapping[str, Any], sidecar_started_at: str) -> str:
    """#2110 review_reaped_for key. The compare-and-set stays under the caller's lock."""
```

```python
# reviewer_claim/apply.py
class QuotaConsequence(StrEnum):
    REPO_BACKOFF = "repo_backoff"   # PR path (ADR-0009): backoff + ledger + review_quota_exhausted, in the settle lock
    LEDGER_ONLY = "ledger_only"     # Local path (open #2089): ledger only, written at the hit, outside the lock

class DispatchEventShape(StrEnum):
    PR = "pr"        # review_dispatch every pass with launched/failed/quota_hit/round kinds/interdiff/fleet fields
    LOCAL = "local"  # review_dispatch only when something launched: {pr_numbers, local}

@dataclass(frozen=True)
class DispatchDifferences:
    resolve_head: Callable[[int], tuple[str, str] | str]  # (branch, head) or a per-PR error text
    stamp_issue_number: bool
    quota: QuotaConsequence
    event_shape: DispatchEventShape
    event_extras: Mapping[str, Any]                       # e.g. selection.fleet_report_fields()

@dataclass(frozen=True)
class ReviewSubject: pr_number: int; issue_number: int | None

@dataclass(frozen=True)
class DispatchReport:
    claimed: tuple[int, ...]
    launched: tuple[Mapping[str, Any], ...]   # {"pr", "issue", "pid", "process_start_time"}
    failed: tuple[Mapping[str, Any], ...]     # {"pr", "error"}
    quota_hit: bool

def run_reviewer_dispatch(app: Any, subjects: Sequence[ReviewSubject], *, role_sel: RoleSelection,
                          role_cfg: OrchestratorConfig, differences: DispatchDifferences) -> DispatchReport:
    """Claim, launch, settle. Never raises for a per-PR problem (ADR-0009); never waits on a Reviewer.
    Caller contract: fleet review lock realized and clamped; not dry-run (both callers return earlier)."""
```

### What is hidden

The per-stage key sets, including today's irregular ones (a stale pending reap does not null `review_dispatched_at` and writes no `number`, `stalled_review_reap.py:959-998`; a stale dispatched reap does not null `review_dispatch_pending_at`, `:999-1050`; an unclaimed packet writes `number`, `:1158-1167`). Burn or refund per cause, including #583 (throttled with `review_turn_limit_summary_posted` stays counted, `:656-668`) and the API-error bound of 0 degrading to a plain death (`:746-749`). The streak matrix and both thresholds. The #1351 rule. The two timeouts and their consumers. Cap precedence. The `review_reaped_for` key format. In the shell: the two-phase protocol (pending claim saved before any launch; launches outside the lock; settle under a second lock; a crash in between recovered by the stale timeout), effort arm and turn cap resolved once at claim time, the harness argument and 16 launch keywords, throttle and quota tail recognition and the stop-the-batch rule, `role_selection.after_review_launch`, per-path quota consequence and timing, and literal Event kinds at the emit site.

### Call sites before and after

The sweep's throttled branch (`stalled_review_reap.py:656-744`, two 40-line branches today) becomes one:

```python
change = step(pr_state, ReviewerDied(DeathCause(classification.value), failed_at=w.started_at), policy)
record = change.over(pr_state)
if change.counted:
    record["number"] = w.issue_number   # unchanged: today only counted deaths write it
state["prs"][pr_key] = record
event_payload = {"pr_number": w.issue_number, "pid": w.pid, "started_at": w.started_at,
                 "reason": change.reason, "throttled_until": throttled_until,
                 "backoff_suppressed": backoff_suppressed}
# Event append, stalled.append, remove_review_checkout, w.reap_sidecar: unchanged, once
```

`_local_dispatch_reviewers` (`local_lanes.py:867-1049`, about 180 lines) becomes:

```python
def _head(pr_number: int) -> tuple[str, str] | str:   # nested: a top-level def here is installed
    record = _wf.load_state_locked(self.paths.state_file).get("prs", {}).get(str(pr_number), {})
    branch = str(record.get("branch") or record.get("headRefName") or "")
    if not branch:
        return "branch missing on record"
    head = self._read_packet_head_oid(pr_number)
    return (branch, head) if head else "packet head missing"

report = run_reviewer_dispatch(
    self, [ReviewSubject(n, None) for n in selected], role_sel=role_sel, role_cfg=role_cfg,
    differences=DispatchDifferences(resolve_head=_head, stamp_issue_number=False,
                                    quota=QuotaConsequence.LEDGER_ONLY,   # open issue #2089
                                    event_shape=DispatchEventShape.LOCAL,
                                    event_extras={"local": True}))
result.update(claimed=list(report.claimed), launched=list(report.launched),
              failed=list(report.failed), quota_hit=report.quota_hit)
return result
```

`dispatch_reviews` (`workflow.py:4880-5278`) becomes the same call with a `_pr_head` closure over `self.gh.pr_view`, `stamp_issue_number=True`, `REPO_BACKOFF`, `DispatchEventShape.PR` and `selection.fleet_report_fields()` as extras. Its sweeps, quota gate, Rescue tier partition, selection, pre-filters and cap Escalation stay above the call; its result assembly stays below.

## 7. Dependency strategy

- **state.json:** in-process for `decide` (record in, `ClaimChange` out; callers keep their lock, their write route and, in the stalled sweep, the merge-on-write save; `over` always returns a new dict). The shell does two lock / load / save cycles through `state.state_lock`, `state.load_state` and `app.write_gate` only (Convention B), so atomic writes and the `events.db` dual write are unchanged. Local-substitutable in tests (real `state.json` under `tmp_path`).
- **GitHub:** not touched by the package. The PR path's head lookup is the `resolve_head` closure over `app.gh`; `FakeGitHub` and `LocalFileGitHub` keep working. `OSError`, `GitHubError` and `ValueError` raised by it become per-PR failures, as today.
- **Processes:** launch goes through `app.host.launch`, unchanged. Liveness is passed as a zero-argument callable so the probe stays lazy and is consulted in today's order and against today's host (`_reviewer_pid_alive` uses `host.current()`; the dry-run view uses `self.host.probe`).
- **Clock:** predicates take `now`, delegated unchanged to `state.is_claim_stale`. Step values carry their instants as strings. The shell stamps with `state.utc_now` at the same points as today.
- **No ports value.** No test that reaches the apply phase patches `utc_now`, `state_lock`, `load_state`, `save_state` or `is_claim_stale` on `charlie_work.workflow`; the 50 `launch_claude_worker` patches sit below the launch Host port and keep intercepting through `review_launch._wf()`. The one late-binding need, `resolve_review_turn_cap`, is removed by a verbatim move (step 8).

## 8. Testing

**Characterization first (no source change).**

- `tests/test_reviewer_claim_sites.py` plus a `tests/_reviewer_claim_sites_driver.py`: one case per existing write site, through its real entry point, snapshotting the claim-field projection and Events. It stays unedited through every no-behaviour-change step.
- `tests/test_reviewer_dispatch_parity.py` with `_reviewer_dispatch_parity_driver.py` and `_reviewer_dispatch_parity_table.py`, in the style of `tests/test_verdict_parity.py`: each scenario through `dispatch_reviews` (FakeGitHub) and `_local_dispatch_reviewers` (LocalFileGitHub) with `FakeReviewLauncher`. `DECLARED_DIFFERENCES` rows fail when unmatched and when never exercised. This is also the app-level test #2089 asks for.
- Three pre-shell pins: an empty selection on the PR path still saves state and emits `review_dispatch`; the pending claim is on disk when the first launch is called; the Local Quota ledger entry is written before the settle lock is taken.

**At the new interface.**

- `tests/test_reviewer_claim_decide.py`: tables over plain dicts with no patches and no files. `step` by record shape; properties (input never mutated, `over` returns a new object, keys always in the owned set, refund never negative, `Claimed` then `LaunchAbandoned` restores the count); `claimable` and `reap_view` across stage, age (4, 6, 14, 16 minutes, missing, malformed), liveness, caps, `sidecar_fresh`; probe call counts.
- `tests/test_reviewer_claim_apply.py`: the shell with `fake_host(launch=FakeReviewLauncher(...))` and a stub `resolve_head`.
- `tests/test_reviewer_claim_field_ownership.py`: AST ratchet. Per-file counts of claim-key writes outside `reviewer_claim/`, shrink-only, starting at today's census; final allowlist: `state.py` (the release primitive), `unescalate_reset_fields.py` (data tuples), `devin_review_resume.py` (resume re-stamp), and the `review_reaped_for` write in `misc_review_verdicts.py`. It also asserts every owned re-arm field is in `UNESCALATE_PR_RESET_FIELDS` (set comparison, not order).

**Existing tests and their patch sites.**

- Unchanged and still intercepting: the 50 `charlie_work.workflow.launch_claude_worker` patches, those on `launch_devin_session` and `run_cross_family_review`, the patch of `throttle_signatures.parse_reset_clock_time`, and the `stalled_review_reap.remove_review_checkout` patches.
- Unchanged: the 49 files asserting raw claim keys, `tests/test_cli_reap_reviews.py` (same row keys), `tests/test_fix_probe_livelock.py` (the `_is_review_dispatchable` wrapper and its `charlie_work.workflow` re-export stay, so the anchor at `tests/test_dispatch_selection_split.py:345-346` holds), `tests/test_issue_1069_unreadable_reviewer_log.py`, `tests/test_issue_1808_provider_api_error.py`, `tests/test_issue_1351_review_dispatch_attempt_count_reset.py`. The sweep rewiring never edits them.
- Rewritten in step 9: `tests/test_review_fleet_gate_guard.py`. Exempt exactly the function `run_reviewer_dispatch` (as `host/launch.py` is exempt today); treat any function referencing `run_reviewer_dispatch` as a launch site needing the three gate names; keep both dispatchers as positive controls. In the same step `tests/test_charlie_work_dispatch_sessions.py:214-250` gains `run_reviewer_dispatch` and its file in the scanned target set, or the claim site silently leaves that probe.
- Retired: nothing in this plan. Pure tests are added beside end-to-end ones. Retiring redundant end-to-end leaves needs the collect-gate exemption Escape hatch and is an Operator decision for a later PR.

## 9. Migration plan

Ratchet notes common to every step: `workflow.py` is 5396 at mark 5400 and the mark must equal `ceil(live / 200) * 200` (`tests/test_file_size_ratchet.py:464`), so any step that crosses a bucket lowers `file_size_ratchet_baseline/src/charlie_work/workflow.py.count` in the same PR. `local_lanes.py` (1590) and `stalled_review_reap.py` (1543) stay at mark 1600 until under 1400. `stalled_review_reap.py` must stay inside `[1308, 1573]` (`tests/test_stalled_review_reap_split.py:142-143`), keep exactly ten top-level names, and import nothing from `workflow`. No top-level def is added to any `orchestration/` module. The AST-equivalence gate only sees same-name moves, so steps 4 to 7, 9 and 10 have no mechanical certificate; steps 2 and 3 are the evidence.

1. **Vocabulary.** Add **Reviewer claim** and **Claimable** to `CONTEXT.md` (section 10). Files: `CONTEXT.md`. Behaviour change: none.
2. **Pin every claim write site.** Files: `tests/test_reviewer_claim_sites.py`, `tests/_reviewer_claim_sites_driver.py`. Behaviour change: none. Gates: collect-only sees additions only; new test files under the 800-line cap.
3. **Two-path parity table and pre-shell pins.** Declare today's differences: quota consequence (#2089), Quota ledger timing, `issue_number` stamp, both Event shapes and cadences, cap Escalation bookkeeping and preconditions, miss-streak block, process cap, in-flight basis, backstop, `failed_at` None, prompt-check order. Files: the three parity files; `tests/test_charlie_work_dispatch_reviews_launch.py`. Behaviour change: none.
4. **Package with the refund rule.** Create `model.py`, `decide.py`, `__init__.py` with `LaunchAbandoned` and `DeployInterrupted`; the six refund copies call `step`. Add the ownership ratchet at today's counts. Files: `reviewer_claim/*`, `workflow.py`, `local_lanes.py`, `stalled_review_reap.py`, `misc_review_verdicts.py`, `review_provider_outage.py`, `tests/test_reviewer_claim_decide.py`, `tests/test_reviewer_claim_field_ownership.py`. Behaviour change: none. Gates: every touched file shrinks; `misc_review_verdicts.py` keeps its write-gate-exempt markers and raw writes; the new package has importers in the same PR (dormant-island test).
5. **Predicates.** Add `claimable`, `reap_view`, `cap_reached`. `_is_review_dispatchable` keeps its signature and becomes the gather wrapper. `_open_review_claims` uses `reap_view` and probes only dispatched rows. The PR cap Escalation takes its reason from `cap_reached` and `pr_extra` from `step({}, CapExhausted(at)).fields`. Files: `decide.py`, `dispatch_selection.py`, `orchestration/state_review_reap.py`, `workflow.py`, decide tests. Behaviour change: none. Correct the `state_review_reap.py` docstring.
6. **Sweep and provider outage.** `stalled_review_reap._detect_and_handle_stalled_reviews` uses `ReviewerDied` and `WentStale`; the two Sidecar-less branches call `reap_view` with `sidecar_fresh` (the same predicate the dry-run view calls); `apply_provider_api_error` takes `counted` and `streak` from `step`. Backoff arming, the once-per-sweep latch, checkout removal, Sidecar reaping and the merge-on-write save do not move. Files: `stalled_review_reap.py`, `review_provider_outage.py`, `decide.py`, decide tests. Behaviour change: none (`number` stays caller-written on counted deaths only). Gates: band, ten names, no `workflow` import; map `DeathCause(classification.value)` inline.
7. **Verdict, packet and first sweep.** `verdict_rules.py:218-234` spreads `VerdictRecorded`; `review()` and `_local_build_packet` spread `PacketBuilt(head)` and lose their #1351 copies (the comment moves to `decide.py`); `misc_review_verdicts.py` uses `VerdictMissed` at `:299-307` and `reap_key` at `:495-498`. Files: `verdict_rules.py`, `workflow.py`, `local_lanes.py`, `misc_review_verdicts.py`, decide tests. Behaviour change: none. Net: `tests/test_verdict_parity.py`, `tests/test_verdict_rules_characterisation.py`.
8. **Verbatim move of the turn-cap helpers.** `_max_touched_file_line_count`, `structure_turn_cap_multiplier`, `resolve_review_turn_cap` (`workflow.py:563-637`) to `src/charlie_work/review_turn_cap.py`, re-exported through `workflow.py`. Files: those two. Behaviour change: none. Gate: AST-equivalence certifies it.
9. **Apply shell; the Local path adopts it.** Create `apply.py`; replace `local_lanes.py:867-1049`. The Local early return before the fleet lock (`local_lanes.py:834`) stays. Rewrite the fleet gate guard; extend the dispatch-sessions target set. Files: `reviewer_claim/apply.py`, `local_lanes.py`, `review_fleet_gate.py` (docstring), `tests/test_reviewer_claim_apply.py`, `tests/test_review_fleet_gate_guard.py`, `tests/test_charlie_work_dispatch_sessions.py`. Behaviour change: none intended. One declared ordering change: the shell checks the prompt before calling `resolve_head`, so the fresh record read happens after the prompt check (differs only if that read raises). Gates: `apply.py` uses the write gate exclusively; literal Event kinds at the emit site; check the Event-kind consumer markers.
10. **The PR path adopts the shell.** Replace `workflow.py:4880-5278`. Files: `workflow.py`, `file_size_ratchet_baseline/src/charlie_work/workflow.py.count` (about 330 lines out; lower to the new bucket), `tests/test_review_fleet_gate_guard.py`, and, if the Operator agrees, `docs/adr/0011-...md`. Behaviour change: none. Land it when no other open PR touches `dispatch_reviews`.
11. **Local: stale and orphaned claims become claimable.** The Local scan asks `claimable` for pending and dispatched claims instead of counting them all in flight. Behaviour change: a Local pending claim past 5 minutes, or a dead dispatched claim past the 15 minute backstop, can be reclaimed without waiting for the sweep. Files: `local_lanes.py`, parity table, `tests/test_local_lane.py` (985 of 1000: add cases to the parity table instead).
12. **Local: failed claim with no `failed_at`.** Behaviour change: such a record becomes claimable; today it is held forever. Files: `local_lanes.py`, parity table.
13. **Local: shared selection.** Build `{pr, issue}` candidates after the Local pre-filters (recorded Verdict, missing prompt) and call `_select_review_dispatch_candidates` with the fleet cap and `dataclasses.replace(cfg, max_consecutive_turn_limit_misses=0, max_local_review_processes=0)`. Local candidates carry no `mergeable` field, so merge-conflict routing cannot fire. Behaviour change: in-flight for `max_concurrent_reviews` is counted from live Reviewers (`sessions.live_reviews`) instead of claim fields, and a record whose issue is escalated is skipped. Files: `local_lanes.py`, parity table, `tests/test_fleet_review_cap.py` (Local cases seed live Reviewers with the sessions fake).
14. **Local: turn-limit backstop.** Drop the first override; the Local cap Escalation takes its reason from `cap_reached`. Behaviour change: a Local record at `max_consecutive_turn_limit_misses` stops being claimed and is escalated with `max_consecutive_turn_limit_misses_exceeded`. Block and Escalation land together.
15. **Local: per-repo Reviewer process cap.** Drop the second override. Behaviour change: on default config a Local repo runs at most `max_local_review_processes` Reviewers instead of `max_concurrent_reviews`.
16. **Local: cap Escalation preconditions (optional).** Behaviour change: Local cap Escalation fires for records at cap regardless of cooldown, Verdict presence or prompt presence, as on the PR path. The Local block still writes no failed claim unless the Operator asks.
17. **Local: Event payloads converge (optional).** `DispatchEventShape.LOCAL` is removed. Behaviour change: Local `review_dispatch` Events are emitted every pass with the PR fields plus `local: True`; `review_samples` and experiment reports start counting Local launches. Check `tests/test_event_kind_consumers.py` and rollup fixtures.
18. **Close out.** Ownership ratchet at its final allowlist; docstrings in `_local_dispatch_reviewers`, `dispatch_reviews`, `review_fleet_gate.py` updated; note on #2089 that the remaining gap is one `QuotaConsequence` value plus a gate in `_local_lane`. Behaviour change: none.

## 10. Invariants and decision records

- **CLAUDE.md invariants preserved.** Types are frozen dataclasses. All writes go through `write_gate` and `charlie_work.atomic_write`. State stays in labels plus `state.json`; field names do not change. Events keep the dual write (ADR-0005) and literal kinds. Label strings are untouched (the cap Escalation label edge stays in the callers). The launch Host port never blocks and returns errors as values (ADR-0009). Runner allocation and `EXIT_RESTART_REQUESTED` are not touched.
- **ADRs.** ADR-0001, 0005, 0008 and 0009 are respected. ADR-0009 names the quota consequence for `dispatch_reviews`; this design keeps it on the PR path and makes the Local path's absence explicit. Proposed: ADR-0011, "Reviewer claim policy has one owner; path differences are declared inputs", or an amendment to ADR-0009 (open question).
- **CONTEXT.md additions.**

| Term | Definition | Avoid |
|---|---|---|
| **Reviewer claim** | The hold one PR head has on a Reviewer: its stage (pending, dispatched, failed, completed, or none), attempt count and streaks, kept on the PR record in `state.json`. | Review lock, dispatch slot |
| **Claimable** | A PR head whose Reviewer claim allows a new Reviewer to be claimed now. Distinct from Dispatchable, which is about issues. | Dispatchable (for PRs), eligible |

The quota consequence reuses ADR-0009's wording ("reviewer-quota backoff"); no new term.

## 11. Risks, and the case for leaving this alone

- Steps 9 and 10 are rewrites with no mechanical certificate in the most heavily tested area (66 files mention `dispatch_reviews`). A difference neither the snapshots nor the parity table assert (payload key order, the exact moment a ledger write happens) could ship.
- `over` must always return a new dict. The stalled sweep's merge-on-write save diffs the entry snapshot against rebound records; an identity return or a mutation would drop or clobber a concurrent unescalate.
- The fleet gate guard rewrite could open the #2039 hole (an uncounted Reviewer launch). It must exempt one function, not the module, and keep both positive controls.
- Steps 11 to 17 change production behaviour for Local repos. Step 13 makes brief over-dispatch above `max_concurrent_reviews` possible on the Local path, as on the PR path today. Step 11 trusts the liveness probe; a probe that fails closed would double-dispatch.
- `workflow.py` is 4 lines under its mark; any merge from main that grows it can turn a step red until step 10 lands.
- The neighbouring candidates (typed launch request, dead-Reviewer classification) touch the same lines and must be sequenced after steps 10 and 6.

**The strongest argument for leaving this alone**, from the verification pass, unsoftened: every literal sits next to the comment that explains why that site differs (which timestamp becomes `failed_at`, why this death refunds and that one burns, why the Local cap Escalation leaves the claim alone). Those differences were each bought with an incident. A transitions module either takes a parameter per difference, and its interface approaches its implementation, or normalises them, and 49 test files that assert raw key values will catch any normalisation as a behaviour change. The file-size ratchets mean every touched site must net-shrink in the same PR. A careful maintainer could reasonably keep the literals and add a schema test instead. On the dispatch side: the Local copy is 318 lines that have been stable since the Role chain landed, the Mikado plan deliberately left `dispatch_reviews` as a guarded residual, and the one drift that matters (#2089) could be fixed with a ten-line call to the existing gate, leaving the two copies alone until a third dispatcher appears.

This design answers the first half by encoding the irregular shapes as data (no normalisation) and the second by making the Local path the first adopter; it does not refute either. Stopping after step 3 still leaves the repo with a parity table and #2089's missing test, which have value on their own.

## 12. Open questions for the operator

1. Vocabulary: accept **Reviewer claim** and **Claimable** in `CONTEXT.md` before any code, or choose other words?
2. A new ADR (number 0015, assigned across the eight designs) for the shared claim policy, or an amendment extending ADR-0009 to the Local path?
3. #2089: give the Local path the reviewer quota gate, keep `LEDGER_ONLY` as a declared difference, or decide separately after step 10?
4. Each Local behaviour change is a separate yes or no: step 11 (stale and orphaned claims reclaimable), 12 (`failed_at` None claimable), 13 (live-Reviewer in-flight counting and escalated-issue skip), 14 (turn-limit backstop), 15 (process cap, a lower default concurrency), 16 (cap Escalation preconditions), 17 (Event payload convergence, which changes dashboard means and experiment reports).
5. Shell adoption order: Local path first, as proposed, or PR path first for deployment reasons?
6. May redundant end-to-end tests be retired with the collect-gate exemption once table tests cover them, and if so in a separate later PR?
7. Should the field-ownership guard be a hard shrink-only ratchet from step 4, as proposed, or advisory until step 18?
8. Sequencing against the typed launch request and the dead-Reviewer classification work: which lands first and pays the rebase?
