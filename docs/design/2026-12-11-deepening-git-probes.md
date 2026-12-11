# Git probes: typed, three-valued git questions for the orchestrator's own repository

**Status:** Approved by the Operator on 2026-12-11, as amended by the [decision register](2026-12-11-deepening-decisions/git-probes.md). Where this document and the register differ, the register wins. The migration plan is filed as issues: see [the step list](2026-12-11-deepening-decisions/steps.md#git-probes), which also says which steps an earlier defect fix already delivered, which were dropped and which sit behind a gate. The probe's third answer is called inconclusive (not unknown); `Relation` and `tip_relation` are not built, because step 15 landed another way and step 17 is dropped; the ADR is number 0011.

## 1. Summary

Add one leaf module, `src/charlie_work/git_probes.py`, that owns the argv, timeout class, retry eligibility and exit-code reading for a small set of git questions about the orchestrator's own repository and its worktrees. Read probes answer yes, no or could not determine. Two network mutations carry their retry class: fetch may retry, push may not. It is a typed-operation layer over the existing generic runner, not a Host port. Callers keep their own policy for "could not determine". Twelve migration steps change no decision; seven later steps each change one named reading.

## 2. Problem

Git is reached by building an argv list inline wherever a fact is needed and reading the `RunResult` on the spot. The survey counted 228 literal `["git", ...]` lists in 39 files under `src/`, 110 of them in `src/charlie_work/worktree.py` (recounted here: 110). At each site a reader has to re-derive three things: which directory the command runs in, whether it may sit behind the retry wrapper, and whether a failure means "no" or "could not tell". The third is the recurring defect class in this area.

**The same question, asked many ways.**

- Ancestry: `worktree._is_ancestor` (`worktree.py:1324`), `local_lane.is_ancestor` (`local_lane.py:182`), `main_sync_git.is_ancestor` (`main_sync_git.py:205`), `main_ci_reclaim._is_strict_ancestor` (`main_ci_reclaim.py:149-175`), plus four inline uses in `worktree.py` (`:2257`, `:2329`, `:2440`, `:4728`). The survey described three different failure semantics. Reading the code corrects that: all four in-scope helpers read any error as `False` (`RunResult.ok` is `returncode == 0 and error is None`, `subprocess_runner.py:176-177`, so `main_sync_git`'s `returncode == 0` is the same reading); only `main_ci_reclaim` adds an object pre-check, in a private copy of `worktree._object_exists` whose docstring says it was reimplemented because the original is module-private (`main_ci_reclaim.py:131-147`). The drift is in what each caller does with `False`.
- Commits ahead of base: eight inline `merge-base` then `rev-list --count` blocks in `worktree.py` (`:1062`, `:1109`, `:1272`, `:2289`, `:2502`, `:3702`, `:3766`, `:4513`), each with its own reading of a failure at either stage.
- Remote branch tip: the same `ls-remote origin refs/heads/<branch>` at `worktree.py:953`, `:973`, `:2269` and `:4613`. `salvage_push_stranded_commits` runs it twice in a row (`:1215`, `:1221`).

**Concrete defects.**

1. *Reset guard fails open.* In `_worktree_refuse_to_reset_reason`, when the branch is not on origin and `merge-base` succeeds but `rev-list --count` fails, the function returns `None`, which permits the reset (`worktree.py:2299-2313`). Confirmed by reading, and by a scratch reproduction run in this session against the real function: a branch with one unpushed commit and no origin returns the refusal text normally and `None` when the `rev-list` call times out. There is no test for it in the tree. This is the class of closed issue #1011.
2. *Recovery reads a failed count as "no commits".* `has_commits = rev_list_result.ok and int(...) > 0` at `worktree.py:3713` and `:3777-3779`, while a failed `merge-base` four lines later reads as "has commits to be safe". The `int()` is unguarded. Confirmed by reading.
3. *Salvage push reads an ancestry error as "diverged".* `worktree.py:1234`; `salvage_retry` classes `diverged` as "someone else may be writing the branch" (`salvage_retry.py:81-92`). Confirmed by reading.
4. *Rework attach relies on two failed probes.* When the branch exists only on origin, both ancestry probes at `worktree.py:4054-4055` exit 128 and the "diverged" path creates the local branch at `:4074`. Reproduced in this session: `create_worktree(rework=True)` on such a clone logs exit 128 twice, then `git branch -f` succeeds, with `reclaimed='reset-origin:different-patch-id'`. This is not a defect to fix here, it is a constraint: "unknown ancestry" includes the ordinary state "local branch absent".

**The only seam is a module global.** 22 installs of a fake on `worktree.run_captured` across 11 test files, 5 patches on `worktree._run_remote_captured` in 3 files, and 1 on `worktree_stranded_tip.run_captured` (recounted here). Production code is shaped around the name: `_run_remote_captured` forwards `extra_env` only when given because tests install narrow stubs, and binds `run_command` explicitly so the patch keeps intercepting (`worktree.py:110-146`); `worktree_pr_lanes.py:80-96` imports nine names back from `worktree` inside a function for the same reason. The patch does not reach satellites that import `subprocess_runner.run_captured` directly, so `worktree_stranded_tip.py` takes the network runner as a parameter and both it and `worktree_archive.py:27-30` redeclare the timeout constant.

**Retry safety is a comment.** "The push must not go through `run_remote`" lives in prose at `worktree_stranded_tip.py:129-136`.

## 3. What already exists

- **Closed issues.** #1777 and #1778 made `worktree._run_remote_captured` the one retry point for read-only remote git. #1011 fixed one fail-open probe in place. #1971 gave the Local path a three-valued ref probe (`local_lane.probe_branch_ref`, `local_lane.py:88-110`). #2228 is the precedent for routing scattered probes through a Host port (ProcessProbe); this design explains in section 5 why git does not follow it.
- **The exit-code allow-list.** `worktree_archive._is_confirmed_missing_ref` (`worktree_archive.py:33-60`): with `rev-parse --verify -q`, exit 1 and nothing else means "does not resolve". Exit codes, never stderr text.
- **Exemplars to copy.** `main_sync_git.py` (named operations, real-repository tests, `main_sync.py` contains no argv); `git_retry.run_git_with_retry` (injectable runner resolved at call time, `git_retry.py:105-129`); `worktree_stranded_tip.preserve_stranded_branch_tip` (frozen typed result, one mutating call kept off the retry path); `salvage_retry` (every skip reason classified into exactly one set, enforced by a source-derived test at `tests/test_salvage_retry.py:601-636`); `safe_ref` (validation before argv, issue #659); `subprocess_runner.command_failure_message` (stderr-first failure text, issue #817).
- **Fast real repositories.** `tests/_worktree_fixtures.py` (`_init_repo`, `_init_bare_remote_and_clone`, `_clone_with_pushed_branch`, `_seed_diverged_branch`, `_reject_pushes`) on the per-process templates in `tests/_git_templates.py` behind `CI_FLEET_TEST_REUSE`.
- **Nothing in flight.** No git port, git-probe issue, ADR or design document exists.

## 4. Goals and non-goals

**Goals**

- One place knows git's exit-code contracts, the timeout class of each command and which commands may be retried.
- "Could not determine" is a distinct, typed answer that cannot be read as "no" by accident.
- Each caller still decides what "could not determine" means for it. Some fail open on purpose (`salvage_branch_reachable_from_main`), some fail closed (the reset guard).
- Twelve migration steps that change no decision, then one named step per intended change.
- Tests of the module run real git; faults enter through one runner field.

**Non-goals**

- A Host port with a fake. Not placed in `host/` (documented stdlib-only leaf, `host/__init__.py:3-5`).
- `supervise.py` and `ci_fleet_anchor.py`. They run git against other checkouts during self-deploy with their own timeouts.
- Local mutations (`worktree add`, `branch -D`, `reset --hard`, `merge`, `update-ref`), the four `worktree list --porcelain` parsers, default-branch resolution and the has-origin predicate. See section 6.5.
- Restructuring `create_worktree` or unifying the writer-marker checks. Those are separate candidates; this one is an enabler for them.
- Retiring the `worktree.run_captured` module global. 16 of its 22 test installs fault commands this module does not serve.
- Changing any timeout value.

## 5. Designs considered

**A. One handle, one comparison verb (smallest interface).** A frozen `Git(cwd, run)` handle with six verbs and one `Answer[T]` type; ancestry, object existence and commits-ahead collapse into `compare(a, b)` over a single `rev-list --left-right --count`. It gives the smallest caller interface and removes the direction of `--is-ancestor` from call sites. Not chosen: it swaps the git command under about 20 safety decisions, so the reset guard cannot be migrated without a behaviour change; its always-peeled `tip` reopens the #1011 class (section 6.4); "unknown" and "nothing there" are both `.value is None`; it deletes `local_lane.is_ancestor`, which about 22 test assertions call; and it has no yes/no answer type, which the agreed scope names.

**B. Named probes behind kept wrappers (strangler migration).** Free functions (`is_ancestor`, `ref_tip`, `commits_ahead`, `remote_branch_tip`, `dirty_paths`, `fetch_origin`, `push_to_origin`) returning frozen three-valued values; every existing helper name stays as a thin wrapper that collapses three values to today's shape; argv and timeouts are byte-identical during migration. It is the only plan whose steps are neutral by construction, and its unpeeled `ref_tip` is the only tip probe that adds no new fail-open. **Chosen as the base.** Its weaknesses are fixed here: two runner parameters and a `timeout_seconds` override on every probe (replaced by one bound value per client), `failure.command[1]` as caller code (replaced by a named stage), a raw `RunResult` on the failure value (replaced by two named texts), an unspecified push error text, a second has-origin subprocess, and an oversized last step.

**C. Gather, decide, apply at the size of one git question (house style).** A package of six files: pure argv builders returning a frozen `GitCall`, pure readers as decision tables, a shell that executes, a `GitPorts` value. It has the best typed outcomes (`Count.stage`, `TipRelation`, a push receipt) and the best decomposition of behaviour changes, and it found the reset-guard fail-open. Not chosen as the base: it also peels every tip probe, it turns an unfetched remote tip (a deterministic condition) into a retried probe failure, it spends six files and an internal test surface on six small exit-code tables, and "ports" invites reading it as a Host port. Grafted from it: the stage field, the typed push status, the tip relation, the named behaviour steps and per-client timeouts as facts.

## 6. Recommended design

### 6.1 Placement

One file at the package root, `src/charlie_work/git_probes.py`, about 350 lines including the moved porcelain parser, under the 800-line cap for new files (`tests/test_file_size_ratchet.py:114`). Not under `orchestration/`, where every top-level def is installed as an `OrchestratorApp` method. It imports only `subprocess_runner`, `git_retry` and `safe_ref`; those import the standard library, each other and the stdlib-only `transient_errors` at module top (`git_retry.py:49-51`; `subprocess_runner` reaches `process_utils` only through a function-level import), and none of them imports `worktree`. `local_lane.py` imports `worktree` at module top (`local_lane.py:33`), so `git_probes` must stay below `worktree` in the import graph, and it does. The retry composition for read-only network calls goes down into `git_retry.py` as a sibling of `run_git_with_retry`, so the transport owns retry once, as in ADR-0006.

### 6.2 Interface

```python
# src/charlie_work/git_probes.py
RunCommand = Callable[..., RunResult]
# Always called as run(argv, cwd=..., timeout_seconds=...). The only other keyword
# ever passed is extra_env, and only when a fetch caller supplied one.

@dataclass(frozen=True)
class GitExec:
    """How one client module runs git: its runner and its timeout classes."""
    run: RunCommand | None = None   # None: subprocess_runner.run_captured, looked up on every call
    local_seconds: int = 60         # local reads: one attempt
    remote_read_seconds: int = 20   # ls-remote, fetch: retried (git_retry.run_remote_read)
    push_seconds: int = 60          # push: exactly one attempt, never retried

DEFAULT_EXEC: GitExec

@dataclass(frozen=True)
class ProbeFailure:
    stage: str        # "validation" | "rev_parse" | "merge_base" | "rev_list" | "ls_remote" | "status" | "push"
    timed_out: bool
    error_text: str   # error-first (RunResult.error, else stderr); keeps "timed out after Ns"
    message: str      # stderr-first with the argv (command_failure_message)

class Tri(Enum): YES; NO; UNKNOWN

@dataclass(frozen=True)
class Answer:                       # a yes/no question
    state: Tri
    failure: ProbeFailure | None = None      # set exactly when UNKNOWN
    yes: bool; no: bool; unknown: bool       # properties, mutually exclusive
    def __bool__(self) -> NoReturn: ...      # TypeError on every instance

@dataclass(frozen=True)
class RefTip:                       # where a name points
    state: Tri                               # YES present, NO confirmed absent, UNKNOWN
    sha: str | None = None                   # set exactly when present
    failure: ProbeFailure | None = None
    present: bool; absent: bool; unknown: bool; exists: Answer   # properties
    def __bool__(self) -> NoReturn: ...

@dataclass(frozen=True)
class CommitCount:
    count: int | None                        # None exactly when unknown
    failure: ProbeFailure | None = None      # failure.stage is "merge_base" or "rev_list"
    positive: bool; zero: bool; unknown: bool
    def __bool__(self) -> NoReturn: ...

@dataclass(frozen=True)
class DirtyPaths:
    paths: tuple[str, ...]                   # empty when unknown; read .unknown first
    failure: ProbeFailure | None = None
    unknown: bool
    def __bool__(self) -> NoReturn: ...

class PushStatus(Enum):
    ADVERTISED; REJECTED; PUSH_TIMED_OUT; READBACK_FAILED; NOT_ADVERTISED

@dataclass(frozen=True)
class PushOutcome:
    status: PushStatus
    remote_sha: str | None = None            # what origin advertises at remote_ref, when read
    failure: ProbeFailure | None = None
    def landed(self, sha: str) -> bool: ...  # ADVERTISED and remote_sha == sha, nothing else

# Local reads. cwd is the repository root or one worktree; it decides what HEAD and the index mean.
def ref_tip(cwd: Path, ref: str, *, via: GitExec = DEFAULT_EXEC) -> RefTip: ...
def commit_exists(cwd: Path, sha: str, *, via: GitExec = DEFAULT_EXEC) -> Answer: ...
def is_ancestor(cwd: Path, ancestor: str, descendant: str, *, via: GitExec = DEFAULT_EXEC) -> Answer: ...
def commits_ahead(cwd: Path, base: str, tip: str, *, via: GitExec = DEFAULT_EXEC) -> CommitCount: ...
def count_commits(cwd: Path, start: str, end: str, *, via: GitExec = DEFAULT_EXEC) -> CommitCount: ...
def dirty_paths(cwd: Path, *, ignore: Callable[[str], bool] | None = None,
                via: GitExec = DEFAULT_EXEC) -> DirtyPaths: ...

# Network read.
def remote_branch_tip(cwd: Path, branch: str, *, via: GitExec = DEFAULT_EXEC) -> RefTip: ...

# Network mutations.
def fetch_origin(cwd: Path, *refspecs: str, extra_env: dict[str, str] | None = None,
                 via: GitExec = DEFAULT_EXEC) -> RunResult: ...
def push_to_origin(cwd: Path, refspec: str, remote_ref: str, *,
                   via: GitExec = DEFAULT_EXEC) -> PushOutcome: ...

# Added by step 15, for the two sites that ask both directions:
class Relation(Enum): SAME; BEHIND; AHEAD; DIVERGED; UNKNOWN
def tip_relation(cwd: Path, mine_sha: str, theirs_sha: str, *,
                 via: GitExec = DEFAULT_EXEC) -> tuple[Relation, ProbeFailure | None]: ...

# src/charlie_work/git_retry.py (new sibling of run_git_with_retry)
def run_remote_read(command: list[str], *, cwd: Path | str, timeout_seconds: int,
                    run_command: Callable[..., RunResult] | None = None,
                    extra_env: dict[str, str] | None = None) -> RunResult: ...
```

"Ref exists" is `ref_tip(...).exists` and "branch exists on origin" is `remote_branch_tip(...).exists`; a separate function for each would be a pass-through. Worker-authored dirty paths are `dirty_paths(path, ignore=<non-worker-product matcher>)`; the matcher is a fact passed in, so the module imports no config.

Each client module binds its runner and timeouts once, in a private constant, and passes it as `via`:

```python
# worktree.py
_GIT = git_probes.GitExec(run=_late_bound_run_captured,          # looks up worktree.run_captured per call
                          local_seconds=_DEFAULT_TIMEOUT_SECONDS,
                          remote_read_seconds=_REMOTE_TIMEOUT_SECONDS)
```

`local_lane.py` binds its own `run_captured` and 120 seconds; `main_sync_git.py` and `main_ci_reclaim.py` bind 30 seconds. No timeout changes and no probe takes a timeout argument. `worktree_archive.py` uses the default runner and 60 seconds today, which is `DEFAULT_EXEC`; `worktree_stranded_tip.py` does the same for its local reads and its push, but its `ls-remote` reads go through the injected `worktree._run_remote_captured`, so it is handed `worktree`'s `_GIT`.

### 6.3 Rules of the interface

- **Never raises on a git failure.** An invalid ref or revision is answered unknown at stage `validation` and git is not run. The one deliberate exception is `__bool__`: using a result as a condition is a programming error and raises `TypeError` on every instance, so the first test that runs the line catches it.
- **A probe never decides what unknown means.** Callers read `.yes`, `.no`, `.present`, `.absent`, `.zero`, `.positive` or `.unknown`. No result has a boolean field, and `__post_init__` rejects inconsistent states, so unknown cannot be read as "nothing" through a raw field.
- **Retry eligibility belongs to the operation.** `remote_branch_tip`, `fetch_origin` and the read-back inside `push_to_origin` go through `git_retry.run_remote_read`. The push itself is one call. `push_to_origin` refuses a refspec that starts with `+`.
- **Test injection order** (recorded in the ADR): a real repository state first, the `GitExec.run` field second, replacing a probe by name last and only when the caller is far from where the `GitExec` is built.

### 6.4 What is hidden

- **Exit-code contracts**, verified on git 2.43 in a scratch repository in this session: `merge-base --is-ancestor` is 0 yes, 1 no, 128 for an unknown object; `ls-remote` answers "absent" with exit 0 and empty stdout and exits 128 with no origin; `cat-file -e` exits 128 for a missing object, which is the same code as "not a repository".
- **The peel trap.** `rev-parse --verify -q <name>` exits 1 only when the name does not resolve, but exits 0 and echoes the input for any 40-hex string, present or not, and exits 0 for a ref whose commit object is missing. `rev-parse --verify -q <rev>^{commit}` exits 1 for a missing name, a missing object and a non-commit alike. So the exit-1 rule of `worktree_archive.py:33-60` holds only unpeeled, and one tip verb cannot serve both questions. `ref_tip` asks unpeeled, on ref names, and answers unknown without running git when handed a full-length hex object name. `commit_exists` asks peeled, on shas, and builds the suffix after `safe_ref` validation (which rejects `^`).
- **`commits_ahead` is two commands**, `merge-base <base> <tip>` then `rev-list --count <merge-base>..<tip>`, the same two callers run today. No merge base is unknown at stage `merge_base`, not zero. Non-integer output is unknown at stage `rev_list`.
- **The porcelain v2 argv and record parser** (`_parse_status_v2_paths`, `worktree.py:1714`), moved verbatim.
- **Push verification.** One push at `push_seconds`, then a retried `ls-remote` of `remote_ref`. A failed push is not read back. The five statuses keep apart what today is one string: refused, push timed out, read-back failed, nothing advertised, something advertised.
- **Two failure texts.** `error_text` is error-first and keeps `run_captured`'s "timed out after Ns" wording, which `salvage_retry.is_transient_push_failure` matches behind the `push_failed:` prefix (`salvage_retry.py:60-109`) and `tests/test_salvage_retry.py:252` pins as `push_failed: command exited 1`. `message` is stderr-first for human-facing reasons. A stderr-first push error would let a hook message containing "timed out after" turn a refused push into a retried one, so wrappers that feed `salvage_retry` use `error_text`.

### 6.5 Call sites not served

- Has-origin (`worktree._has_origin_remote`, `worktree.py:925`; `main_sync_git.has_origin`, `main_sync_git.py:57`). Not in the agreed probe list, and it has importers outside the client set (`orchestration/misc_worker_dispatch.py:46`, `foreman/tree.py:22`). A three-valued version (exit 0 yes, 2 no, else unknown) is a natural follow-up; see section 12.
- `local_lane.probe_branch_ref`: already three-valued. Moving it from `show-ref` to `rev-parse` changes the reading for a ref whose object is missing (128 against 0); its one caller maps both to `probe_failed` (`local_work_park.py:386-391`), so there is no gain worth the difference.
- Revisions that may be a sha or a ref (the base at `worktree.py:2246-2251`, `local_lane.resolve_ref_sha`), the local merge-base run through the network runner at `worktree.py:4727-4730`, and the un-retried fetch at `worktree.py:1039-1043`: left inline; moving them changes a reading or a timeout class.
- `main_sync_git.fetch_default` (`--unshallow`, 60s or 300s) and the `main_ci_reclaim` fetch: stay on `run_git_with_retry` directly. `main_sync_git.read_checkout_state` stays.
- The multi-pattern `ls-remote` in `worktree_stranded_tip.py:166` calls `git_retry.run_remote_read` with the `GitExec` fields; `for-each-ref --contains` at `:199-211` stays inline.
- All local mutations, `worktree list --porcelain` parsers, default-branch resolution, `supervise.py`, `ci_fleet_anchor.py`, `janitor.py`, `attempt_refs.py`, `attempt_resume.py`, `git_pull_blockers.py`, `dirty_tree.py`, and the local probes in `foreman/tree.py`.

### 6.6 Two call sites, before and after

`main_ci_reclaim.py:149-175`. Before: equality check, two `_object_exists` calls (`cat-file -e`, read as `.ok`), then `merge-base --is-ancestor` read as `.ok`. After step 5 the helpers keep their names; after step 20 the pre-checks go, because unknown and absent get the same policy here:

```python
def _is_strict_ancestor(repo_root: Path, ancestor_sha: str, descendant_sha: str) -> bool:
    if ancestor_sha == descendant_sha:
        return False
    # an unfetched object or a broken checkout is "could not determine", which is not a yes
    return git_probes.is_ancestor(repo_root, ancestor_sha, descendant_sha, via=_GIT).yes
```

`worktree.py:2285-2318`, the reset guard when the branch is not on origin. Before: inline `merge-base`; on failure return the refusal text; inline `rev-list --count`; refuse only if it succeeded with a positive digit string; otherwise `return None`. After step 7 (no behaviour change; the fail-open is kept and pinned):

```python
ahead = git_probes.commits_ahead(repo_root, base, local_sha, via=_GIT)
if ahead.unknown and ahead.failure.stage != "rev_list":
    return <refusal text without a count, as today>
if ahead.unknown or ahead.zero:
    return None              # pinned in step 1: a failed rev-list permits the reset today
return <refusal text with ahead.count, as today>
```

After step 13, one line of policy changes:

```python
if ahead.unknown and ahead.failure.stage == "rev_list":
    raise WorktreeProbeFailedError(f"commit count probe failed: {ahead.failure.message}")
```

## 7. Dependency strategy

- **git, local and network: local-substitutable.** Production and tests run real git. A bare repository on disk stands in for origin. Faults are canned `RunResult`s from the runner in `GitExec(run=...)`. There is one implementation, nothing is registered on `host.current()`, and the value is deliberately not called a port.
- **Processes.** Only the git child, through the runner. No `Popen`, nothing waits on a Worker, so the Adapter non-blocking invariant is untouched.
- **Clock.** None read. Backoff sleep and jitter stay inside `git_retry` with its injectable `sleep` and `random_uniform`.
- **Filesystem.** Reached only through git; `cwd` is a `Path` the caller already holds. No JSON is written, so `atomic_write` is not involved.
- **state.json and events.** Not read, not written. Callers keep emitting through `_record_event`, `append_event(state_path=...)` or `log_event`. The write-gate ratchet is not engaged: git push is outside the write gate's primitive set (`tests/test_write_gate_enforcement.py:88`), and `push_branch` keeps threading `dry_run` itself and short-circuits before calling `push_to_origin`.
- **GitHub and config.** Not touched. Label strings are not involved.

## 8. Testing

**Characterization first (step 1, tests only).** New files, each under the test-module attachment fence (the review pass measured about 33 top-level tests per module), built on `tests/_worktree_fixtures.py`:

- The four in-scope ancestry helpers on yes, no, unknown object, non-repository cwd and an injected timeout.
- Site rows: the reset guard returns `None` when `rev-list` times out on an unpushed branch (labelled as the defect step 13 flips), refuses when `merge-base` fails, and returns the "diverged" text when the local-against-remote ancestry errors; recovery reads a failed `rev-list` as no commits and a failed `merge-base` as has commits; salvage push returns `diverged` on an ancestry error; `salvage_branch_reachable_from_main` returns `False` on any error; `merge_branch_into_base` takes the merge route when the fast-forward check errors.
- Two separate rework-attach rows: branch only on origin (creates the branch, today's `reclaimed` value), and both tips resolved with the ancestry probes faulted (moves the branch to origin).
- Push text: `push_branch`'s `(ok, error)` for a rejected push, a timed-out push, a timed-out read-back and a read-back mismatch.
- Fault fakes come from a new helper, `tests/_git_probe_faults.py`, that faults a named operation and holds the one table of argv prefixes; a test in step 5 checks that table against what each probe really sends.

**Tests at the new interface.** `tests/test_git_probes_local.py` and `tests/test_git_probes_remote.py`, real repositories plus `GitExec(run=fake)`:

- `ref_tip`: branch present; missing branch and unborn `HEAD` absent; non-repository, exit 128, timeout and spawn error unknown; a full-length hex name unknown with the runner never called; a ref whose object was deleted is present (documented, with `commit_exists` answering no for its sha).
- `commit_exists`: yes; no for an absent sha and for a tree; unknown outside a repository.
- `is_ancestor`, `commits_ahead` (zero, N, unrelated histories unknown at `merge_base`, garbage output unknown at `rev_list`), `count_commits`, `dirty_paths` (tracked edit, rename, nested untracked, dot-prefixed path, `ignore`, runner failure unknown and never an empty clean answer).
- `remote_branch_tip`: present, absent, unknown with no origin; a transient stderr is retried; one bare timeout gets one more attempt; every call uses `remote_read_seconds`.
- `push_to_origin`: each of the five statuses; exactly one push call even when stderr looks transient; a `+` refspec refused; the runner sees only `cwd=` and `timeout_seconds=`.
- `bool()` raises on every result type; with `run=None` a patch of `subprocess_runner.run_captured` is seen.

**Existing tests.**

- *Keep intercepting, unedited:* `tests/test_worktree.py:514`, `:556` (no fetch or `ls-remote` during pristine reclaim, issue #461) and `:602` (asserts the `ls-remote` timeout equals `worktree._REMOTE_TIMEOUT_SECONDS`); `tests/test_worktree_recovery_probes_and_salvage.py:171` and `:277`; `tests/test_worktree_clean_pr_lanes.py:124`. They work because `_GIT.run` looks up `worktree.run_captured` on each call, `ref_tip` is unpeeled so the two exact-argv fakes still match, and the `ls-remote`, fetch and status argv are byte-identical.
- *Never touched:* the installs that fault unserved commands (`tests/test_worktree.py:674`, `:703`, `tests/test_worktree_remove_fallback.py:60`, `tests/test_worker_tmp_isolation.py:256`, `:308`, `tests/test_worktree_list_worktrees.py`, `tests/test_worktree_clean_worktrees_orphan_sweep.py:192`, `tests/test_worktree_rework_reuse.py:291`, `tests/test_fix_conflict_worktree.py:364`); the by-name patches of `remote_branch_head_sha`, `remote_branch_ahead_count` and `push_branch` on `charlie_work.workflow` and elsewhere, whose names and flat return shapes stay; `tests/test_main_sync_git.py`; the four `_is_strict_ancestor` tests at `tests/test_main_ci_reclaim.py:176-214`; every test that calls `local_lane.is_ancestor`.
- *Rewritten:* the five `_run_remote_captured` patch sites (`tests/test_worktree_foreign_adoption_recovery.py:446`, `:504`; `tests/test_worktree_stranded_tip.py:500`, `:596`; `tests/test_foreman_collect.py:288`) move onto the `worktree.run_captured` seam in step 2. In step 11 `tests/test_worktree_stranded_tip.py` replaces its `run_remote` spy and its patch of `worktree_stranded_tip.run_captured` (`:136`) with one recording runner in a `GitExec`.
- *Relocated under the same leaf names* (the collect-only gate requires a removed leaf to reappear in a sibling, `tests/test_collect_only_gate.py:15-16`): the four tests of `tests/test_worktree_remote_captured.py` to `tests/test_git_retry.py` as tests of `run_remote_read` with `run_command=` injected (step 4); the four `_is_confirmed_missing_ref` tests (`tests/test_worktree_recovery_probes_and_salvage.py:188-240`) to `tests/test_git_probes_local.py` as `ref_tip` cases (step 12); the one `_object_exists` test (`tests/test_main_ci_reclaim.py:168`) keeps its name over `commit_exists` (step 20).
- *Retired:* the characterization files. Each behaviour step edits the row it flips; step 20 folds surviving rows into the site's own test file and deletes the rest. That is a real leaf removal and needs the collect-gate exemption, an Escape hatch only a human applies.

## 9. Migration plan

Each step is one issue and one PR for one Worker and leaves the tree green. `worktree.py` is 5785 lines against a 5800 mark (marks move in quanta of 200), so every step that touches it must end net-negative there.

1. **Characterize probe readings (tests only).** Files: `tests/test_git_probe_sites_characterization.py`, `tests/test_git_push_text_characterization.py`, `tests/_git_probe_faults.py`. Behaviour change: none. Gates: collect-only (additions pass), cross-test import guard (underscore helper only), test-module fence.
2. **Move the five `_run_remote_captured` patch sites onto `worktree.run_captured` (tests only).** Files: `tests/test_worktree_foreign_adoption_recovery.py`, `tests/test_worktree_stranded_tip.py`, `tests/test_foreman_collect.py`. Behaviour change: none. Gates: leaf names unchanged. This is what lets the probes take one runner and no second "remote runner" parameter.
3. **ADR-0011 and the CONTEXT.md entry (docs only).** Files: `docs/adr/0011-git-questions-are-typed-probes-with-three-valued-answers.md`, `CONTEXT.md`. Behaviour change: none. Needs the operator's acceptance before step 5.
4. **`git_retry.run_remote_read`.** Move the body of `worktree._run_remote_captured` (retry plus one more attempt after a bare timeout, `extra_env` forwarded only when given); the worktree function becomes a three-line binding of `worktree.run_captured` and `_REMOTE_TIMEOUT_SECONDS`. Files: `src/charlie_work/git_retry.py`, `src/charlie_work/worktree.py`, `tests/test_git_retry.py`, `tests/test_worktree_remote_captured.py` (keeps one new test that the binding is late-bound). Behaviour change: none. Gates: declared rewrite (AST gate advisory); `worktree.py` shrinks by about 25 lines.
5. **Land `git_probes` local probes with its first client.** `GitExec`, `ProbeFailure`, `Answer`, `RefTip`, `CommitCount`, `ref_tip`, `commit_exists`, `is_ancestor`, `commits_ahead`, `count_commits`. `main_ci_reclaim._object_exists` and `_is_strict_ancestor` become wrappers reading `.yes`; the pre-checks stay. Files: `src/charlie_work/git_probes.py`, `src/charlie_work/main_ci_reclaim.py`, `tests/test_git_probes_local.py`. Behaviour change: none in readings; `_object_exists` issues `rev-parse --verify -q <sha>^{commit}` in place of `cat-file -e`, and shas from the GitHub API gain `safe_ref` validation. Gates: `tests/test_dormant_fleet_marking.py` needs an importer in `src/` in the same PR; new classes must pass the attachment-budget check.
6. **`worktree.py`: the client binding, ancestry, commit-exists and local-tip sites.** Add `_GIT`. `_is_ancestor` and `_object_exists` keep names and bool returns over the probes; the inline uses at `:2257`, `:2329`, `:2440` read `.yes`; the reset guard's local-tip probe (`:2209-2231`) uses `ref_tip`. Files: `src/charlie_work/worktree.py`. Behaviour change: one branch the code itself calls unreachable (exit 0 with empty stdout) reads as probe failed. Gates: net-negative line count; all fakes listed in section 8 pass unedited.
7. **`worktree.py`: commit-count sites, per-stage policy kept.** The eight blocks listed in section 2 use `commits_ahead` or `count_commits` and reproduce today's outcome from `failure.stage` and `error_text`. Files: `src/charlie_work/worktree.py`. Behaviour change: none in decisions; a non-integer count at the two recovery sites reads as no commits where it would have raised `ValueError`. Gates: every `skip_reason` literal stays in the source of `salvage_push_stranded_commits` (`tests/test_salvage_retry.py:601-636`); largest shrink of `worktree.py`. Split into salvage and inspection halves if the diff is too wide.
8. **Network reads.** Add `remote_branch_tip` and `fetch_origin`. `_remote_branch_exists` and `_remote_branch_head_sha` become wrappers; the reset guard's inline `ls-remote` (`:2266-2283`) uses the probe and rebuilds its two messages from `timed_out` and `error_text`. Files: `src/charlie_work/git_probes.py`, `src/charlie_work/worktree.py`, `tests/test_git_probes_remote.py`. Behaviour change: none. Gates: `tests/test_worktree.py:602` unedited.
9. **`dirty_paths`.** Move `_parse_status_v2_paths` verbatim; `_worker_authored_dirty_paths` becomes the matcher over the probe and still raises `WorktreeProbeFailedError` on unknown. Files: `src/charlie_work/git_probes.py`, `src/charlie_work/worktree.py`, `tests/test_git_probes_local.py`. Behaviour change: none. Gates: verbatim move, so the AST-equivalence gate applies to the parser.
10. **Local path and main-sync clients.** `local_lane.is_ancestor` and `branch_head_sha`, `main_sync_git.is_ancestor` and `count_commits` keep their names over the probes with their own `GitExec` (120s and 30s). Files: `src/charlie_work/local_lane.py`, `src/charlie_work/main_sync_git.py`. Behaviour change: none in readings; `branch_head_sha`'s argv gains `-q`. Gates: `tests/test_local_lane.py` (985 of a 1000 mark) is not edited.
11. **`push_to_origin`.** `push_branch` keeps its name, `dry_run` short-circuit, argv (`git push origin <branch>`), `(ok, error)` shape and five error texts over it. `preserve_stranded_branch_tip` takes a `GitExec` in place of `run_remote` and reads its local timeout from it, threading the `GitExec` into `_remote_ref_holding_tip` for the inline `for-each-ref` call; `worktree.py:3307` passes `_GIT`. Files: `src/charlie_work/git_probes.py`, `src/charlie_work/worktree.py`, `src/charlie_work/worktree_stranded_tip.py`, `tests/test_worktree_stranded_tip.py`, `tests/test_git_probes_remote.py`. Behaviour change: none. Gates: step 1's push text rows and `tests/test_salvage_retry.py:252` unedited.
12. **Satellites and fetch sites.** `worktree_archive.py` uses `ref_tip` at its three `rev-parse` sites and loses `_is_confirmed_missing_ref`, keeping its timeout constant for the inline `git branch` call at `:126-129`; `worktree_pr_lanes.py` imports `_GIT` in place of four names; `review_checkouts.py` and the fetch sites in `worktree.py` that go through `_run_remote_captured` use `fetch_origin`. Files: those four plus `tests/test_git_probes_local.py`, `tests/test_worktree_recovery_probes_and_salvage.py`. Behaviour change: none. Gates: relocated leaves keep names; the facade re-export of the deleted helper is removed in the same PR.
13. **Behaviour: the reset guard refuses when the count probe fails.** Files: `src/charlie_work/worktree.py`, the characterization file. Behaviour change: a failed `rev-list` after a successful `merge-base` on a branch not on origin raises `WorktreeProbeFailedError` instead of permitting the reset.
14. **Behaviour: recovery reads an undetermined count as "has commits".** At `worktree.py:3701-3717` and `:3765-3781`. Behaviour change: such a dispatch takes the rework-style attach instead of heading for prune.
15. **Behaviour: rework attach refuses on a real ancestry probe failure.** Resolve `refs/heads/<branch>` first: absent keeps today's path exactly (the branch is created from origin). With both tips resolved, `tip_relation` decides, and `UNKNOWN` raises `WorktreeProbeFailedError` before any snapshot or `git branch -f`. Behaviour change: a transient git error no longer moves the local branch to origin. Both Adapters already map this error class to `worktree_probe_failed` (`claude_code.py:1219-1224`); a bare `RuntimeError` would map to no failure kind.
16. **Behaviour: salvage push reads the remote once and names a failed ancestry probe.** One `ls-remote` where there are two; the commit-exists check stays before ancestry because `remote_head_not_local` and a probe failure have different classes; unknown ancestry returns a reason classed transient. Files also include `src/charlie_work/salvage_retry.py`. Behaviour change: an escalation path becomes a bounded retry; one fewer network call.
17. **Behaviour: the Local path merge does not merge on an undetermined fast-forward check.** `merge_branch_into_base` (`local_lane.py:413-420`) uses `tip_relation` over the two shas it already holds. Behaviour change: unknown returns a non-merged outcome instead of the no-fast-forward route.
18. **Behaviour: the reset guard tells an unfetched remote tip from a failed probe.** At `worktree.py:2328-2334`, `commit_exists(remote_sha)` first: "no" keeps today's "diverged" refusal (someone else pushed; a deterministic finding), and only unknown ancestry with both objects present raises `WorktreeProbeFailedError`. Behaviour change: failure kind only, for the second case.
19. **Behaviour: salvage retry decides on `PushStatus`.** Carry the status on `SalvagePushResult`; `is_transient_push_failure` stops matching "timed out after". Behaviour change: whether a read-back timeout still counts as transient becomes an explicit choice (today it does, by accident of wording).
20. **Retire leftovers and add a shrink-only guard.** Delete private wrappers with no caller, drop the redundant pre-checks in `main_ci_reclaim`, fold or delete the characterization files, run `scripts/refresh_file_size_ratchet.py`, and add `tests/test_git_probe_argv_ratchet.py`: an AST scan counting the probe argv shapes (`merge-base --is-ancestor`, `rev-list --count`, `ls-remote origin refs/heads/`, `cat-file -e`) outside `git_probes.py`, with a shrink-only baseline and `supervise.py`, `ci_fleet_anchor.py`, `janitor.py` and `foreman/tree.py` excluded by name. Behaviour change: none. Gates: collect-gate exemption for the retired leaves. `_run_remote_captured` and `_has_origin_remote` stay; `foreman/tree.py` still imports them.

Steps 13 to 19 are independent of each other and each can be declined without affecting the rest.

## 10. Invariants and decision records

- **CLAUDE.md, preserved.** Every value type is `@dataclass(frozen=True)`. External-process errors come back as values. No JSON, state or event write is added. No label string appears. Nothing touches runner allocation or `EXIT_RESTART_REQUESTED`. Adapters are not changed and nothing blocks on a Worker.
- **ADR-0001 to ADR-0010: none contradicted.** ADR-0006 is the analogy: it kept a generic request at the transport and put typed operations in the capability layer above it. For git the generic transport already exists (`run_captured`, `run_git_with_retry`); this adds the typed layer above it and leaves retry in the transport.
- **A new ADR is warranted: ADR-0011.** It records four decisions that are easy to undo by accident: git questions about the orchestrator's own repository are typed probes with three-valued answers and there is no git Host port; a probe never decides what "could not determine" means; pushes never sit behind retry; the scope stops at `supervise.py` and `ci_fleet_anchor.py`. It also states that `worktree.run_captured` survives as the worktree client's runner binding, so a later reader does not take it for an oversight.
- **CONTEXT.md.** One proposed addition: **Git probe**, "a named git question about the orchestrator's own repository that answers yes, no or could not determine; the caller owns what the third answer means", avoid "git port". The code in this area still says "rescue" for capture refs and "lane" for code paths, against CONTEXT.md; this design adds neither word and does not rename existing ones.

## 11. Risks, and the strongest argument for leaving this alone

**Risks**

- `bool()` raising turns a missed migration into a `TypeError` at run time. Inside `create_worktree` that is a failed dispatch, not a wrong reset, but the repo has no static type checker, so review and the real-repository suite are the only net. Step 20's scan can also flag a probe result used directly as a condition.
- Argv parity is what keeps existing fakes intercepting. A probe that adds a flag or a keyword breaks narrow stubs in confusing ways; the argv table check in step 5 and the "only `cwd=` and `timeout_seconds=`" tests are the defence.
- `worktree.py` has 15 lines of headroom. A Worker that adds explanatory comments at each migrated site can overshoot the mark; steps 4 and 7 are ordered to buy headroom early.
- Steps 13 to 18 turn quiet wrong answers into refusals and retries. On the operator's Windows host an index lock or a held file handle produces exit 128, so `worktree_probe_failed` redispatches will rise and some will reach the redispatch cap. Each step is separately revertable and should be watched in `events.db`.
- "Could not determine" from ancestry mixes deterministic causes (an operand that does not resolve) with transient ones. Steps 15 and 18 handle the two known cases; a future fail-closed change that skips the resolve-first check will loop on a deterministic condition.
- Two styles coexist permanently. After step 20 roughly 60 argv lists for unserved commands remain in `worktree.py`. The shrink-only guard names four argv shapes and does not stop new ones.
- The exit-code readings were verified on git 2.43; code comments cite 2.45. The real-repository tests must run on Windows CI, where exit-code assumptions have failed before.
- This work, the `create_worktree` restructuring and the writer-verdict candidate all edit the reset guard and recovery blocks. Landing them concurrently will conflict.

**The strongest argument for leaving this alone.** Real git in a temporary repository is already the substitute implementation, and the best git module in the repo is deep without any fake. Callers legitimately want different answers to "the probe failed": salvage_superseded fails open on purpose, main_sync's branch-checked-out check fails closed, and the reset guard raises a distinct probe-failed error. A typed "could not determine" value still leaves that policy at each caller, so the module may relocate the judgment without removing it. 228 sites will not migrate, two styles will coexist for years, and the 110 sites in worktree.py sit in a file at its ratchet mark where every touched block is safety code. The existing function-level injection (run_remote in worktree_stranded_tip, the push callable in salvage_retry, run_command in git_retry, GitRunner in git_pull_blockers) already gives fault injection where it was needed.

What this design can say in reply is limited: it serves about 45 of the 110 sites, the defects in section 2 could each be fixed in place in a few lines as #1011 was, and if steps 13 to 19 are never scheduled the tree ends with a cleaner vocabulary and the same fail-open readings.

## 12. Open questions for the operator

1. **Reset guard, failed count (step 13).** Raise the probe-failed error (retry under the redispatch cap, recommended) or refuse with the confirmed-commits reason (judgment Escalation on first occurrence)?
2. **Reset guard, unfetched remote tip (step 18).** Keep the "diverged" judgment Escalation when the remote tip is simply not in the local store, as proposed?
3. **Rework attach (step 15).** Is refusing on a real probe failure wanted, or should today's move to origin stay? Separately: the origin-only attach reports `reclaimed='reset-origin:different-patch-id'`, which is a false reason; give it its own value?
4. **Recovery (step 14).** Read an undetermined commit count as "has commits"?
5. **Salvage push (step 16).** A new skip reason for a failed ancestry probe, or reuse `remote_probe_failed`? Either turns an Escalation into a bounded retry.
6. **Local path merge (step 17).** Should an undetermined fast-forward check return status `error` or a deferral? They route differently for the issue.
7. **Push.** Keep `git push origin <branch>`, or move to an explicit refspec? Managed repositories run pre-push gates that see the local ref, so this is a behaviour decision and is not in the plan. Should a read-back timeout keep counting as a transient push failure (step 19)?
8. **Timeouts.** Keep per-client values (worktree 60/20, Local path 120, main-sync and main-CI reclaim 30) permanently, or unify local probes at 60 seconds as a separate step?
9. **Retry reach.** Should the fetch at `worktree.py:1039` gain the transient-network retry, and should the local merge-base at `worktree.py:4727` leave the 20-second retried runner for one 60-second attempt?
10. **Vocabulary.** Add "Git probe" to CONTEXT.md? Which word is canonical for the third answer: could not determine, undetermined, or unknown?
11. **ADR-0011.** Is it wanted with the four decisions listed in section 10?
12. **Has-origin.** Add a three-valued has-origin probe in a follow-up round? It would touch `orchestration/misc_worker_dispatch.py` and `foreman/tree.py`, which are outside the client list.
13. **Flat public wrappers.** `remote_branch_head_sha`, `remote_branch_ahead_count`, `push_branch` and `branch_head_sha` keep returning `None` or `False` for unknown. Do they stay as policy-carrying names, or is there a later round to move their callers onto three-valued answers?
14. **The shrink-only argv guard (step 20).** Wanted, given the existing set of ratchets?
15. **Collect-gate exemption.** Approve it per step for retired characterization leaves, or require every leaf to be relocated by name?
16. **Sequencing.** This work, the `create_worktree` restructuring and the writer-verdict candidate edit the same blocks of a file 15 lines under its mark. Which lands first?
