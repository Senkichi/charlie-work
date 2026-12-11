# Shared Adapter Launch Phases: Checkout, Post-Spawn Tail, Sidecar Failure Writer

## 1. Status

**Status:** Approved by the Operator on 2026-12-11, as amended by the [decision register](2026-12-11-deepening-decisions/adapter-launch-phases.md). Where this document and the register differ, the register wins. The migration plan is filed as issues: see [the step list](2026-12-11-deepening-decisions/steps.md#adapter-launch-phases), which also says which steps an earlier defect fix already delivered, which were dropped and which sit behind a gate. Step 16 is deferred to its own round, and its ADR is drafted when that round opens; step 12 moves to right after step 4.

## 2. Problem

Two launch functions each implement the whole Adapter launch protocol:
`claude_code.launch_claude_worker` (`src/charlie_work/claude_code.py:971`, 25 parameters) and
`devin_shell.launch_devin_session` (`src/charlie_work/devin_shell.py:234`, 19 parameters).
`devin_review_resume.resume_exec_rejected_review` holds part of a third copy. Each copy
has to be edited when a launch rule changes. Three blocks are duplicated almost line for
line:

1. **Checkout preparation and its failure mapping.** `claude_code.py:1192-1273` and
   `devin_shell.py:336-417` contain the same `try` block, the same catch tuple
   `(OSError, SubprocessError, ValueError, RuntimeError)`, the same five-branch `isinstance`
   ladder (with the same comments) mapping worktree exceptions to `failure_kind`, and the
   same six exception-dependent field expressions. One of those, the `str()` of a
   foreign writer's path (issue #1184), is load-bearing. The teardown rules are also
   duplicated: `claude_code.py:1295-1313` and `devin_shell.py:419-437` both say: remove
   the review checkout for a Reviewer, leave a foreign-adopted worktree alone (issue
   #1476), and otherwise remove the worktree, keeping the branch on a Rework. Recovery
   seeding of the Signal-1 counter (issue #426) is duplicated at `claude_code.py:1100-1105`
   and `devin_shell.py:307-312`, with two copies of `_read_sidecar_inconclusive_count`
   (`claude_code.py:320`, `devin_shell.py:181`). The attempt-snapshot merge is also
   duplicated (`claude_code.py:1280`, `devin_shell.py:468`).
2. **The post-spawn tail.** The same steps run in the same order in three places:
   - read the start time
   - start the terminal-status watcher (no worktree for a Reviewer)
   - write the writer marker, swallowing `OSError`
   - log the issue #646 INFO line
   - write the Sidecar

   The three places are `claude_code.py:1520-1594`, `devin_shell.py:554-641` and
   `devin_review_resume.py:288-307`.
3. **The fate-side classify-and-rewrite writer.** Both writers read the Sidecar, skip it
   if already classified, check the terminal record, classify the log tail, rewrite the
   Sidecar and note the death in the Quota ledger, in the same order. They are
   `claude_code.update_worker_record_with_failure_classification` (`claude_code.py:1658`)
   and `devin_failure_classification.update_session_record_with_failure_classification`
   (`devin_failure_classification.py:132`). Four late-bound shims choose between them
   (`adapter_fate_profile.py:96-127`). There are four real differences:
   - the terminal suffix
   - the Quota ledger `source` string (`claude_code.py:1776` against
     `devin_failure_classification.py:270`)
   - the harness-auth gate and the Harness block hook, which only Devin has
     (`devin_failure_classification.py:232-265`)
   - the Claude writer raises `ValueError` for an unknown kind through `_sidecar_suffix`
     (`claude_code.py:276-279`)

Counts that shape any change:

- `claude_code.py` is 1798 lines against an 1800 file-size mark, so every step that
  touches it must be net negative within one commit.
- About 113 tests (about 133 call sites) call the two launch functions directly.
- About 69 textual patch sites in 27 test files set `create_worktree`,
  `create_review_checkout`, `remove_worktree` or `remove_review_checkout` on `claude_code`
  or `devin_shell`. These include the two fixture helpers and the per-module loops at
  `tests/test_launch_failed_events.py:56-75`.
- `launch_failed` is emitted from 18 call sites in 6 modules (adapters 8, devin_shell 4,
  dispatch_results 2, host/launch 2, claude_code 1, devin_review_resume 1). Exactly-once
  emission is a convention.

No defect needs a fix here. The copies have drifted in ways that are pinned only by
per-Adapter tests, and the extraction must keep each drift (confirmed by reading):

- On a checkout failure, Claude records `prompt_path=""` and a `session_id`. Devin records
  `str(prompt_path)` and no `session_id` (`devin_shell.py:383-410`).
- On a checkout failure, Claude emits the event and then writes the Sidecar. Devin writes
  first and then emits (`devin_shell.py:411-416`).
- On a spawn failure, Devin emits first and then writes (`devin_shell.py:571-574`, `:640`).
  Its record keeps `reclaimed`, the attempt fields and `session_id`. Claude's later
  failure records carry none of those.
- Devin seeds the recovery counter even on a Reviewer launch (`devin_shell.py:307`). Claude
  does not (`claude_code.py:1100`). The seed is never used, because
  `create_review_checkout` takes no recovery argument.
- Devin's start-time read sits inside its `Popen` `try` (`devin_shell.py:568-571`). That
  catch is reachable only under a patched probe, because
  `process_utils.get_process_start_time` (`process_utils.py:246`) returns `None` instead
  of raising.

## 3. What already exists

- `tee_launch.py` is an earlier launch phase that returns a result union and leaves
  teardown to its caller. It keeps patch sites on the Adapter module by reaching back
  through `claude_code` at call time (`tee_launch.py:92-97`). This design uses the same
  idea during extraction.
- `review_checkouts.py` took the review-checkout family out of `claude_code.py` (issue
  #3224).
- `AdapterFateProfile.sidecar` (`SidecarAccess`, `adapter_fate_profile.py:24-35`) already
  tells a caller where each harness keeps its Sidecar and how it is rewritten (issue
  #3092, closed). That is the internal seam phase 3 builds on.
- `devin_terminal_record.maybe_start_terminal_status_watcher` gates the Devin watcher on
  `writes_terminal_record`, looks the profile up through `worker_fate.profile_for`, and
  fails open on a lookup error (`devin_terminal_record.py:58-66`).
- Exemplars to copy:
  - `merge_path/` and `dead_worker_sweep/`: a small frozen ports value of callables.
  - `worker_fate.resolve_fate`: a pure table over frozen facts.
  - `host/`: a Real and a Fake behind one Protocol. Not needed here, because nothing in
    these phases is provided by the host.

## 4. Goals and non-goals

**Goals**

- One home each for:
  - the exception-to-`failure_kind` table
  - the teardown rule
  - recovery seeding
  - the post-spawn order
  - the classify-and-rewrite writer
- Each step lands as one Worker PR and leaves the tree green. Characterization tests land
  before any rewrite.
- Each intended behaviour change is its own named step, and the operator can approve or
  reject each one.
- The extraction PRs edit no existing test. Each retarget PR moves patch sites and removes
  the old names, so a missed site fails with `AttributeError`.

**Non-goals (this round)**

- A launch request value, a per-harness launch policy entry, or narrower signatures for
  the launch functions. The 25 and 19 parameters stay.
- Extracting the spawn itself (`popen_worker`, tee, stdin feeding), prompt delivery,
  notices, argv pins or env.
- Changing `launch_failed` ownership. The emit-site count does not drop in this round.
- Changing `SessionRecord`, `ClaudeWorkerRecord`, or any Sidecar or terminal-record file
  or field name.
- Hardening the case where a live process has no Sidecar because the watcher or the write
  raised. That behaviour is unchanged and is listed as an open question.

## 5. Designs considered

**Minimal (two root modules, three functions).** `prepare_launch_checkout` takes 16
keywords. `record_spawn` and `record_failure` are keyed by view kind, and
`AdapterFateProfile.record_failure` is deleted. This design has the best end-state
interface and removes the most code. It was not chosen as written, for four reasons:

- It moves about 69 patch sites in the same PRs that rewrite launch code.
- Its step 2 leaves `tests/test_launch_failed_events.py` red, because that file patches
  both Adapters in one loop.
- It folds five behaviour changes into extraction steps.
- It makes the Sidecar write for a live process depend on a profile-registry lookup after
  `Popen`.

Its call shapes are kept here as the target of the retarget steps.

**Migration (package `adapter_launch/` plus root `sidecar_failure.py`).** Each phase
takes a frozen ops value. Each launch function builds that value from its own module
globals at call time, so the extraction PRs run every existing test unchanged. Named later
steps delete the scaffolding. This design ranked first because its extraction is proven
by the existing roughly 113 direct-call tests. It is the base of this design, with the
critique's fixes applied:

- The writer is keyed by view kind.
- Imports that could cycle are lazy.
- The behaviour changes are split out of its step 10.
- The INFO line stays on the caller's logger.
- The retired-module leaf for the deleted `devin_terminal_record.py` is added.

**House (gather, decide, apply).** This design has pure tables for checkout failure,
teardown and the fate decision, a field-name drift guard, and non-blocking pinned by a
fake process. It has the best test surface, but it adds about fourteen dataclasses for a
thin pure share. It leaves recovery seeding duplicated. It also makes a test patch
silently vacuous in its step 10 (`tests/test_charlie_work_session_lifecycle.py:323-326`).
Several pieces are grafted from it:

- the `Teardown` enum, fixed at preparation time
- the `WorkerCheckout | ReviewCheckout` union
- the field-name drift guard
- the double pin on non-blocking
- separate PRs for behaviour changes

## 6. Recommended design

### Placement

- A new package `src/charlie_work/adapter_launch/` at the package root, with
  `checkout.py`, `spawned.py` and an `__init__.py` that re-exports the caller-visible
  names.
- A new root module `src/charlie_work/sidecar_failure.py` beside `adapter_fate_profile.py`.
  It runs when a dead Worker or Reviewer is reaped, not at launch.

Neither goes under `orchestration/`, where every top-level def becomes an `OrchestratorApp`
method. Each file stays well under the 800-line cap. The first `src` importer uses
`from .adapter_launch import ...` or `from . import sidecar_failure`, because the
dormant-island graph ignores the bare `from charlie_work import X` form.

### Interface: phase 1, checkout

```python
# src/charlie_work/adapter_launch/checkout.py
@dataclass(frozen=True)
class WorkerCheckout:
    """Fresh, Rework or recovery worktree. Field names are the launch functions' own."""
    branch: str
    worktrees_dir: Path | None = None
    venv_source: Path | None = None
    materialize_dirs: tuple[str, ...] = ()
    rework: bool = False
    recovery: Mapping[str, Any] | None = None
    base_ref: str = ""
    config: OrchestratorConfig | None = None
    prior_sidecar: Path | None = None   # step 4: seeds the Signal-1 counter (issue #426)

@dataclass(frozen=True)
class ReviewCheckout:
    """Detached pr-<N> checkout. Recovery and Rework cannot be expressed here."""
    head_sha: str
    review_checkouts: Path | None = None
    legacy_review_checkouts: Path | None = None

@dataclass(frozen=True)
class CheckoutPlan:
    repo_root: Path
    number: int                 # issue number, or PR number for a Reviewer
    sessions_dir: Path          # the reviews dir for a Reviewer
    spec: WorkerCheckout | ReviewCheckout

class Teardown(StrEnum):
    REMOVE_REVIEW_CHECKOUT = "remove_review_checkout"
    LEAVE_FOREIGN = "leave_foreign"                       # issue #1476
    REMOVE_WORKTREE_AND_BRANCH = "remove_worktree_and_branch"
    REMOVE_WORKTREE_KEEP_BRANCH = "remove_worktree_keep_branch"  # Rework

@dataclass(frozen=True)
class CheckoutReady:
    plan: CheckoutPlan
    worktree: WorktreeInfo      # unchanged type; notices still read rework_conflict etc.
    teardown: Teardown          # decided once, at preparation

@dataclass(frozen=True)
class CheckoutFailed:
    """Every field is a Sidecar field of the same name: **asdict(failed) fills both records."""
    error: str
    failure_kind: str | None = None
    worktree_path: str = ""     # set only for a foreign writer, already str (issue #1184)
    pid: int | None = None
    process_start_time: float | None = None
    inconclusive_probe_deferred_count: int = 0

@dataclass(frozen=True)
class CheckoutOps:
    create_worktree: Callable[..., WorktreeInfo]
    create_review_checkout: Callable[..., WorktreeInfo]
    remove_worktree: Callable[..., Any]
    remove_review_checkout: Callable[..., Any]

def checkout_failure_from(exc: BaseException) -> CheckoutFailed: ...      # pure table
def decide_teardown(spec: WorkerCheckout | ReviewCheckout, *, foreign_adopted: bool) -> Teardown: ...
def prepare_checkout(plan: CheckoutPlan, ops: CheckoutOps | None = None) -> CheckoutReady | CheckoutFailed: ...
def teardown_checkout(ready: CheckoutReady, ops: CheckoutOps | None = None) -> None: ...
```

`ops` is required until step 12. From step 12 its default comes from the phase module's
own bindings. `prepare_checkout` catches exactly the four exception families caught
today. Anything else propagates as it does now. It emits no event and writes no Sidecar.

### Interface: phase 2, post-spawn tail

```python
# src/charlie_work/adapter_launch/spawned.py
R = TypeVar("R", bound=_HasToDict)   # SessionRecord or ClaudeWorkerRecord

@dataclass(frozen=True)
class SpawnedWorker:
    pid: int
    process_start_time: float | None

@dataclass(frozen=True)
class SpawnOps:
    process_start_time: Callable[[int], float | None]
    start_watcher: Callable[[subprocess.Popen[Any], Path | None], object]  # (process, outcome worktree)
    write_marker: Callable[..., object]
    write_sidecar: Callable[[dict[str, Any]], None]

def spawn_ops_for(view_kind: str, sessions_dir: Path, number: int) -> SpawnOps:
    """Step 14 default. Resolved by the caller BEFORE Popen. The watcher gate looks the
    profile up through worker_fate.profile_for and fails open on a lookup error."""

def complete_launch(
    process: subprocess.Popen[Any],
    *,
    checkout_path: Path,
    session_id: str,
    outcome_worktree: Path | None,         # None for a Reviewer
    record_for: Callable[[SpawnedWorker], R],
    ops: SpawnOps,
    announce: Callable[[SpawnedWorker], None] | None = None,
) -> R:
    """Start time, watcher, writer marker (OSError swallowed), announce, then
    record_for(spawned) written as the Sidecar and returned. Reads only process.pid
    and hands process to the poll-only watcher. Never wait(), never communicate()."""
```

`announce` keeps the issue #646 INFO line in the launch function, on that function's own
logger and wall clock, and at the same position relative to the Sidecar write. The resume
path passes `None`. `record_for` stamps `started_at=utc_now()` when the record is
constructed, which is the same position as today.

### Interface: phase 3, fate-side writer

```python
# src/charlie_work/sidecar_failure.py
def record_sidecar_failure(
    view_kind: str, sessions_dir: Path, number: int, *,
    fallback_kind: str | None = None, config: OrchestratorConfig | None = None,
    session_completed: bool = False, now: datetime | None = None,
) -> tuple[str | None, str | None]:
    """Read the Sidecar through profile.sidecar, classify, rewrite failure_kind,
    note a restricting death in the Quota ledger. (None, None) when there is no Sidecar
    or nothing classifies. Harness-auth gate and Harness block hook apply only when the
    profile declares harness_auth_evidence."""

# adapter_fate_profile.py: two required fields, no defaults
@dataclass(frozen=True)
class SidecarAccess:
    path: Callable[[Path, int], Path]
    write: Callable[[Path, dict[str, Any]], None]
    terminal_suffix: str   # "devin" | "claude" | "api" | "opencode"
    failure_source: str    # Quota ledger source, unchanged per harness
```

`AdapterFateProfile.record_failure` stays the caller-facing interface in this round. The
nine calls and ten capability guards do not change:

- `dead_sessions.py:312-313`, `:466-470`
- `apply_stalled.py:116`, `:160-161`
- `reconcile.py:1722`, `:1821`, `:1839`
- `dead_worker_classification.py:257-259`, `:349`, `:385`
- `dead_sidecar_guard.py:67-69`

Its value becomes one late-bound factory, `_bound_record_failure(view_kind)`, that
resolves `sidecar_failure.record_sidecar_failure` at call time. Whether to remove the
field later is an operator question.

### Hidden behind the interface

- the catch tuple and the exception table
- the two error-text shapes
- the `str()` of the foreign-writer path
- `pid` read through an attribute or `getattr`
- the counter carried only on `LiveWorkerRedispatchError`
- `review_checkout_kwargs` folding
- the keyword set passed to `create_worktree`
- recovery seeding and the snapshot merge
- the three-way teardown rule
- the order of the post-spawn steps
- the marker's best-effort rule
- the watcher's worktree argument
- per-harness terminal suffix and ledger source
- the writer's skip, complete, classify and fallback order
- the harness-auth gate and Harness block hook

### Call site before and after (`claude_code.py:1192`)

Before: 82 lines of `try`, the ladder and `_error_record`, plus the 19-line teardown
closure at `:1295`. After (step 3):

```python
prepared = prepare_checkout(
    CheckoutPlan(repo_root, issue_number, sessions_dir,
                 ReviewCheckout(head_sha or "", review_checkouts, legacy_review_checkouts) if review
                 else WorkerCheckout(branch, worktrees_dir, venv_source, materialize_dirs,
                                     rework, recovery, base_ref, config)),
    CheckoutOps(create_worktree, create_review_checkout, remove_worktree, remove_review_checkout),
)   # module globals, read at call time: monkeypatch.setattr(claude_code, ...) still lands
if isinstance(prepared, CheckoutFailed):
    return _write_record(sessions_dir, _error_record(      # still this Adapter's one emitter
        issue_number=issue_number, branch=branch, prompt_path="", command=command_template,
        log_path=str(log_path), session_id=session_id, adapter_kind=adapter_kind,
        provider=provider, state_path=launch_state_path, role=launch_role, model=pinned_model,
        error_class=launch_events.LAUNCH_ERR_WORKTREE, **asdict(prepared)))
worktree = prepared.worktree
...
except OSError as exc:
    teardown_checkout(prepared, ops)     # replaces _teardown_on_launch_failure
```

### Call site before and after (`devin_review_resume.py:288`)

```python
resumed = complete_launch(
    process, checkout_path=checkout, session_id=record.session_id or str(uuid.uuid4()),
    outcome_worktree=None,
    record_for=lambda s: replace(record, command=command, pid=s.pid, started_at=utc_now(),
                                 process_start_time=s.process_start_time, error=None),
    ops=SpawnOps(_get_process_start_time,
                 lambda p, wt: maybe_start_terminal_status_watcher(p, reviews_dir, pr_number, worktree_path=wt),
                 write_worktree_marker,
                 lambda payload: _write_json(_sidecar_path(reviews_dir, pr_number), payload)),
)
pid, start_time = resumed.pid, resumed.process_start_time   # state.json re-stamp unchanged
```

## 7. Dependency strategy

- **state.json and events:** no phase touches them. `launch_failed` stays with
  `claude_code._error_record` and Devin's `_emit_launch_failed` and `_fail`. The new
  modules call none of the write-gate primitives, so no `tests/baselines/write_gate` entry
  is needed.
- **git (local-substitutable):** reached through `CheckoutOps`. Until step 12 the Real is
  whatever the calling Adapter module binds. After that it is the phase module's own
  bindings, not `charlie_work.worktree.*`: `review_checkouts.py:229` resolves
  `remove_worktree` on `worktree` on purpose, and a fake there would also intercept
  review-checkout internals. Phase tests pass recording callables. The real-git tests keep
  the template repos.
- **Processes:** `Popen` and tee stay in the launch functions and in `devin_review_resume`.
  The 19 `popen_worker` patch sites are untouched. The process handle is passed in as a
  fact. The start time keeps going through `process_utils` and is not moved to the
  ProcessProbe Host port: `FakeProcessProbe` returns `None` for unscripted pids, which
  would change Sidecars written under a fake host.
- **Clock:** `started_at` from `state.utc_now()` inside `record_for`. The INFO line keeps
  its own `datetime.now` in the launch function. `now` stays a passed-in fact on the
  writer.
- **Filesystem:** Sidecar paths and writes go through `SidecarAccess`, whose writers are
  the harnesses' `write_json_atomic` wrappers. Terminal records go through
  `terminal_status`. Tests use `tmp_path`.
- **Quota ledger:** an in-process `role_quota_ledger.record_classified_death` call, with
  the source read from `SidecarAccess.failure_source`.
- **Import direction:** `adapter_fate_profile.py:20` imports `worker`, and `worker.py:19`
  and `:25` import from `claude_code` and `devin_shell`. So `sidecar_failure`,
  `spawn_ops_for` and the two delegate writers reach `adapter_fate_profile`, `worker_fate`
  and `harness_auth_block` lazily inside functions, as both writers do today. The
  `adapter_launch` package imports `worktree`, `post_mortem`, `terminal_status` and
  `process_utils` at top level, and never imports an Adapter module.
- **No new Host port and no Protocol.** A second implementation does not exist.

## 8. Testing

**Characterization first.** All files use a few parametrised functions so that the
`test_module` attachment budget stays flat. Each file stays under 800 lines.

- `tests/test_adapter_checkout_failure_matrix.py` (step 1). It parametrises over the launch
  function, the exception, and the mode: Worker, Reviewer, and Reviewer with an empty
  `head_sha`. The exceptions are each worktree exception type (including every
  `WorktreeUnsafeError` kind), plus `OSError`, `SubprocessError`, `ValueError` and
  `RuntimeError`. Each case asserts:
  - the whole Sidecar JSON for a fixed clock
  - exactly one `launch_failed` with error class `worktree`, and the
    `issue_number`/`pr_number` split
  - that no removal ran and no `popen_worker` call happened
  - each drift listed in section 2, as an explicit expectation
  - that a `TypeError` propagates from both launch functions
- `tests/test_adapter_checkout_teardown_matrix.py` (step 1). For every failure stage after
  checkout and every checkout kind (fresh, Rework, foreign-adopted, Reviewer), it asserts
  which removal ran with which arguments.
- `tests/test_adapter_post_spawn_tail_characterization.py` (step 5). It covers three sites
  and asserts:
  - the call order
  - the terminal path suffix per kind
  - `worktree_path=None` for a Reviewer
  - that a marker `OSError` is swallowed
  - byte-level Sidecar JSON
  - the INFO line's logger name and its position before the write
  - that the resume keeps or mints a `session_id`

  It also includes a drift guard: every field `record_for` fills is a field of both
  `SessionRecord` and `ClaudeWorkerRecord`.
- `tests/test_sidecar_failure_writer_matrix.py` (step 9). It calls
  `profile_for(kind).record_failure` for the four kinds and covers:
  - a missing, unreadable or non-dict Sidecar
  - an already classified Sidecar
  - completion proven by the terminal record
  - a throttle that beats the fallback
  - fallback only, and nothing classified
  - `session_completed`
  - the ledger `source` per kind
  - Devin's two harness-auth gates and its hook fields
  - an unknown kind raising `ValueError` through the Claude writer

**At the new interface**

- `tests/test_adapter_launch_checkout.py`:
  - `checkout_failure_from` and `decide_teardown` as pure tables
  - `prepare_checkout` against recording ops: the exact keyword sets, the catch boundary,
    and that it never calls a removal function
  - seeding and snapshot-merge rows from step 4
- `tests/test_adapter_launch_spawned.py`: `complete_launch` with a fake process whose
  `wait()` and `communicate()` raise, and recording ops.
- `tests/test_adapter_launch_guards.py`: a source scan of `adapter_launch/` and
  `sidecar_failure.py` for `.wait(`, `.communicate(` and `emit_launch_failed`, and for
  imports of `claude_code`, `devin_shell`, `adapters` or `workflow`. The existing scan at
  `tests/test_issue_2090_devin_review_exec_resume.py` stops covering the tail once the
  tail leaves that module. From step 14, the file also builds each module's real ops and
  resolves every attribute.
- `tests/test_sidecar_failure.py`: `record_sidecar_failure` per view kind with `tmp_path`
  and no patching.
- `tests/test_adapter_profile_sidecar_access.py`: gains `terminal_suffix` and
  `failure_source` rows.

**Rewritten or retired, and what happens to patch sites**

- Steps 2 to 10 edit no existing test. The ops values read the Adapter module globals at
  call time, so every setattr on `claude_code`, `devin_shell` and `devin_review_resume`
  keeps intercepting. That includes the per-module loops in `test_launch_failed_events.py`
  and `tests/test_claude_code_adapter_launch_review.py:585`.
- Step 11 rewrites, in place and with the same function names, the direct calls of the
  two old writer names. The affected files:
  - `test_claude_code_adapter_failure_classification.py` (9 calls)
  - `test_devin_shell_throttle.py` (8 calls)
  - `test_clean_exit_terminal_record_classification.py`
  - `test_issue_1684_quota_classifier.py`
  - `test_claude_tee_default.py`
  - `test_devin_shell_terminal_record.py`
  - `test_harness_auth_failure.py`
  - `test_harness_auth_resume.py`

  It also retargets the patch at `tests/test_charlie_work_session_lifecycle.py:324` to
  `charlie_work.sidecar_failure.record_sidecar_failure`.
  `test_profile_record_failure_is_late_bound` (`tests/test_worker_fate_seams.py:515`) is
  rewritten against the new target. Its parametrize ids embed the deleted module and
  function names, so the old ids leave and new ones arrive. That PR needs the
  collect-gate exemption Escape hatch.
- Steps 12 and 14 retarget patch sites from a derived scan, not a hand-typed list. Step 12
  moves about 69 checkout-name sites in 27 files to `charlie_work.adapter_launch.checkout`,
  including:
  - the four files that patch both Adapters (`test_launch_failed_events.py`,
    `test_fix_conflict_worktree.py`, `test_fix_failure_kind.py`,
    `test_worktree_foreign_adoption_recovery.py`)
  - the dotted string in `test_dead_worker_pre_classification.py`

  Step 14 moves the tail sites:
  - `tests/test_devin_review_resume_env.py:115-118`
  - `tests/test_issue_2090_devin_review_exec_resume.py:104-108`
  - `tests/test_claude_code_adapter_launch_review.py:585`

  The two `_install_fake_create_worktree` helpers fold into one helper in
  `tests/_adapter_launch_fixtures.py`. `tests/test_devin_shell_terminal_record.py:236`
  keeps patching `worker_fate.profile_for` because the gate still looks up through it.
- Step 15 retires the per-Adapter twins now covered by the matrices, with the Escape hatch
  applied by the operator:
  - from `test_claude_code_adapter_launch_failures.py`:
    `..._create_worktree_failure_does_not_raise` and
    `..._foreign_writer_error_serializes_path_and_writes_clean_sidecar`
  - their two twins in `test_devin_shell_launch_failures.py`
  - the three teardown tests in `test_worktree_foreign_adoption_recovery.py`
  - the throttle and completion cases duplicated in the two classification files

  The real-git end-to-end tests and the dispatch-level propagation tests in
  `test_fix_failure_kind.py` stay.

## 9. Migration plan

Write steps 12 to 15 as issues at the start, so the ops scaffolding cannot become
permanent. Do not run steps in parallel: several touch `claude_code.py` and the same test
files.

1. **Pin the checkout-failure and teardown matrices.** Files: the two new test files.
   Behaviour change: none. Gates: tests only, leaves only added.
2. **One shared missing-`head_sha` text.** Both launch functions raise the same text, for
   example `review launch requires head_sha for PR #N`. Files: `claude_code.py`,
   `devin_shell.py`, the step 1 matrix row. Behaviour change: the Sidecar `error` and the
   `launch_failed` error for an empty `head_sha` no longer name the launch function. No
   reader matches the old text. Gates: line-neutral in `claude_code.py`.
3. **Extract `adapter_launch.checkout`; both launch functions call it in one PR.** Add
   `checkout_failure_from`, `decide_teardown`, `prepare_checkout` and `teardown_checkout`.
   Replace `claude_code.py:1192-1273`, `devin_shell.py:336-417` and both teardown closures.
   The ops are built from module globals. Each launch function still builds its own failed
   record, in its current order. Add `test_adapter_launch_checkout.py` and
   `test_adapter_launch_guards.py`. Files: the package, both Adapter modules, two test
   files. Behaviour change: none. Gates:
   - `claude_code.py` about 55 lines lower
   - the AST-equivalence packet is advisory (declared rewrite; the step 1 matrix is the
     evidence)
   - the dormant-island rule is met (the importer lands in the same PR)
4. **Move recovery seeding and the snapshot merge into the phase.** Add
   `WorkerCheckout.prior_sidecar`, with one counter reader. Delete both
   `_read_sidecar_inconclusive_count` copies. No test references them. Behaviour change:
   Devin no longer reads the old Sidecar on a Reviewer launch that was given a recovery
   dict. This is unobservable, because the review checkout never received the seed.
   Gates: `claude_code.py` net negative.
5. **Pin the post-spawn tail at its three sites.** Behaviour change: none. Gates: tests
   only. The fake processes' `poll()` returns 0, so watcher threads end at once.
6. **Devin reads its start time outside the `Popen` `try`.** Behaviour change: if a
   patched probe raises `OSError`, the launch no longer reports a spawn failure with a
   torn-down checkout. The real probe never raises. Files: `devin_shell.py` and the
   step 5 row.
7. **Extract `adapter_launch.spawned.complete_launch`; both launch functions call it.**
   The ops are built from module globals. `announce` keeps the INFO line in place. Devin's
   spawn-failure path builds and writes its own record and returns early, with emit then
   write as today. Add `test_adapter_launch_spawned.py`. Behaviour change: none. Gates:
   `claude_code.py` about 30 lines lower; declared rewrite.
8. **`devin_review_resume` uses `complete_launch`.** Files: `devin_review_resume.py`.
   Behaviour change: none. Gates: the harness-name PINNED entry stays at 1. The resume
   still does not go through the Reviewer launch Host port.
9. **Pin the fate-side writer and add the required `SidecarAccess.terminal_suffix` and
   `failure_source` fields.** Files: `adapter_fate_profile.py` (two construction sites,
   `:167` and `:209`), the matrix, `test_adapter_profile_sidecar_access.py`. Behaviour
   change: none, because nothing reads the fields yet. Gates: the literals live in the
   file the harness-name ratchet already allows.
10. **Extract `sidecar_failure.record_sidecar_failure`; the two old writers become
    delegates.** The Claude delegate keeps its `ValueError` for an unknown kind. The four
    shims are unchanged, so every existing patch still intercepts. Add
    `test_sidecar_failure.py`. Behaviour change: none. Gates: `claude_code.py` about 110
    lines lower; the PR that takes the file to 1600 lines or fewer must lower the mark to
    1600 in the same diff (the ratchet test fails a lowerable mark left unlowered). The stale-facade sweep may list the delegates; step 11 is named as their
    removal.
11. **One factory replaces the four shims; delete the old writer names.** This also
    deletes the `devin_shell` re-export and the `__all__` entries, updates the docstrings
    that name them, and makes the test rewrites in section 8. Behaviour change: none on
    disk or in events. Two public names disappear. Gates: this PR needs the collect-gate
    exemption for the renamed late-bound leaves.
12. **Retarget the checkout patch sites; the `ops` default comes from the phase module.**
    Delete the four worktree imports from both Adapter modules in the same PR, so every
    stale site raises `AttributeError`. The file list comes from a scan. Behaviour change:
    none. Gates: `tests/test_api_worker.py` is 1185 against a 1200 mark, so its edits
    must be line-neutral. Test names are unchanged.
13. **Apply `writes_terminal_record` to every harness.** Claude-family launches consult
    the profile through `worker_fate.profile_for` and fail open on a lookup error.
    Behaviour change: with a profile flipped to False, claude-code, api and opencode now
    skip the watcher too. Every Popen-backed profile (devin-shell, claude-code, api, opencode) declares True. Files: `claude_code.py` and a
    test row.
14. **Retarget the tail patch sites; the `spawn_ops_for` default; delete
    `devin_terminal_record.py`.** The launch functions and the resume path resolve the ops
    before `Popen`. Add `"devin_terminal_record.py"` to `_RETIRED_LIVENESS_MODULES`
    (`tests/test_host_ports_guard.py:57`) in the same PR, so the per-path leaf at `:278`
    survives as a skipped leaf. Do the same for the per-path leaf in `tests/test_sink_statuses_no_literal_pair.py:67`, which has no retired-module list today, or apply the collect-gate exemption Escape hatch. Behaviour change: none. Gates: no removed leaf once both scans keep the id.
15. **Retire the per-Adapter duplicates.** Tests only. Gates: this PR needs the
    collect-gate exemption Escape hatch. The PR body maps each deleted leaf to its matrix
    id.
16. **End state, a separate design round, sequenced last.**
    - First, one failure constructor that owns `launch_failed` for `claude_code`,
      `devin_shell` and the resume path (6 of 18 emit sites become 1). This is where the
      remaining drift is settled: Devin's `session_id`, and one emit and write order.
    - Then a per-harness launch policy entry beside `AdapterFateProfile`, with api and
      opencode visibly delegating.
    - Only then a launch request, with `CheckoutPlan` as its checkout part, designed
      together with the typed Reviewer request on `host/launch.py`.

    It needs an ADR and a CLAUDE.md wording update. Behaviour changes will be named there.

## 10. Invariants and decision records touched

- **Adapters never block.** `Popen` stays in the launch functions. `complete_launch` reads
  only `pid` and hands the process to the poll-only watcher. This is pinned by the
  raising fake process and by the package source scan.
- **Errors come back as values.** `CheckoutFailed` is a value, and the launch functions
  still return records.
- **`launch_failed` exactly once.** The phases never emit, and this is guarded by the
  scan. The 18 sites are unchanged until step 16.
- **Frozen dataclasses** for every new value type.
- **Atomic writes** through the existing `SidecarAccess.write` wrappers.
- **Label strings, state.json, runner allocation and `EXIT_RESTART_REQUESTED`:** not
  touched.
- **ADRs.** ADR-0009 (`host/launch.py`'s `error_record` as the Reviewer port's failure
  constructor) is untouched, and step 16 must sit below that port. ADR-0005 (dual-written
  events) is unaffected because no event moves. No ADR is contradicted in steps 1 to 15.
  Step 16 needs a new ADR. So would removing `AdapterFateProfile.record_failure`.
- **CONTEXT.md.** Use "launch function", not "driver", which CONTEXT.md lists as a word
  to avoid for Adapter. Proposed additions for the operator to decide:
  - **Terminal record**
  - **Writer marker**
  - **Review checkout**
  - **Launch phase**: one step of an Adapter launch extracted behind a function that
    returns a value

## 11. Risks, and the strongest argument for leaving this alone

- **Drift flattened by accident.** Mitigation: the matrices compare whole Sidecar JSON,
  and each drift is an explicit row.
- **A later edit lets a phase import the worktree functions itself before step 12.** That
  would silently detach the existing patch sites. Mitigation: one sentinel test per launch
  function in step 3 proves that the module-level patch is what the phase calls.
- **The Quota ledger and the Harness block are fleet-wide.** A wrong `failure_source` or
  harness-auth gate would restrict a (harness, model) pair everywhere. Mitigation: the
  step 9 matrix pins both per kind, and the gate keys on `harness_auth_evidence`, not on a
  harness name.
- **The profile registry is cached per process.** The factory must resolve the writer at
  call time, or a test patch leaks or is ignored.
- **`claude_code.py` has 2 lines of headroom.** A Worker that adds the call before
  deleting the old block trips the ratchet mid-PR.
- **The Escape hatch.** Steps 11 and 15 depend on the operator applying it. Without it the
  duplicates stay and the test suite ends up layered.
- **A live process left with no Sidecar.** If the watcher start or the Sidecar write
  raises after `Popen`, that still happens, exactly as today.
- **Conflicts with the Reviewer launch port work (Move A).** It edits the same Reviewer
  fixtures, so the two efforts should not land in the same week.

**Strongest argument for leaving this alone** (the skeptic's, unsoftened): these two
functions are the most invariant-laden code in the repo. They carry:

- non-blocking `Popen`
- errors as values
- the Reviewer read-only pin
- `launch_failed` exactly once
- on-disk Sidecar names read across a self-deploy

About 113 direct-call tests pin their behaviour and would all need rewriting. Some of the
drift between the copies is deliberate: Devin's prompt lives outside the worktree, Devin
has no tee, and Devin writes review permissions instead of a plan-mode pin. A unified
protocol with a policy object needs roughly eight hooks. Such an object, called from one
300-line driver, can be harder to follow than two straight-line functions a reader can
step through top to bottom. New harnesses are rare: one since api. opencode was added as a
505-line wrapper without touching the protocol, which suggests the current shape already
absorbs new harnesses at acceptable cost.

This design answers that argument only in part. It adds no hooks, keeps both launch
functions straight-line, and defers the policy object. But steps 1 to 15 are still
fifteen PRs of churn in hot files, bought for locality rather than for any new
capability.

## 12. Open questions for the operator

1. Patch-site strategy: accept the transitional call-time reach-back (zero test edits
   during extraction, then the retarget steps 12 and 14), or retarget the roughly 69
   sites inside the extraction PRs?
2. Keep `AdapterFateProfile.record_failure` as the caller-facing interface (this design),
   or remove it later in favour of the view-kind function with the None guards dropped?
   Removal revises a documented seam and probably needs an ADR.
3. The collect-gate exemption: are you willing to apply it twice (steps 11 and 15), or
   should those steps be merged into one PR?
4. Approve or reject each behaviour change individually:
   - the shared `head_sha` text (step 2)
   - no Reviewer-launch seeding on Devin (step 4)
   - Devin's start-time read leaving the `try` (step 6)
   - the terminal-record gate for every harness (step 13)
5. The issue #646 INFO line: must it stay on `charlie_work.claude_code` and
   `charlie_work.devin_shell` (this design), and should api and opencode launches stop
   logging `adapter=claude-code` (step 16)?
6. Do you want the "live process with no Sidecar" hardening filed as its own issue, and
   should it land before or after phase 2?
7. CONTEXT.md: which of Terminal record, Writer marker, Review checkout and Launch phase
   should be added?
8. Package layout: is `adapter_launch/` plus root `sidecar_failure.py` acceptable, or do
   you prefer two root modules beside `tee_launch.py`?
9. Phase 3: do you want a pure decide table (gather, decide, apply) for the fate-side
   writer, or is one function tested with `tmp_path` enough?
10. Sequencing: should this round go before or after the Reviewer port typed request, and
    before or after a worktree-area change that returns failure kinds as values? The
    second would shrink `checkout_failure_from` to nothing.
11. Should the step 16 ADR be drafted now, or only when that round opens?
