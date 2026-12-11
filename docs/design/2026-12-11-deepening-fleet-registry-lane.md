# Fleet Registry and Lane Opener: Typed Registered Repos for the Fleet Pass and the Reap Sweep

## 1. Status

**Status:** Approved by the Operator on 2026-12-11, as amended by the [decision register](2026-12-11-deepening-decisions/fleet-registry-lane.md). Where this document and the register differ, the register wins. The migration plan is filed as issues: see [the step list](2026-12-11-deepening-decisions/steps.md#fleet-registry-and-lane-opener), which also says which steps an earlier defect fix already delivered, which were dropped and which sit behind a gate. The behaviour changes of steps 3, 5, 6 and the anchoring half of step 14 landed first as defect fixes; the Lane opener's ADR is number 0014.

No tracking issue exists yet.

## 2. Problem

Turning a fleet.json entry into something a Lane can run is a protocol with no owner.
`fleet_loop` writes it inline at `src/charlie_work/fleet_dispatch.py:2181-2306`: read the
raw entry dict, check `repo_root`, load the layered config with the entry's
`config_path` and `fleet_dir_override` (2229-2234), keep the raw config for the
api-worker report (2237), silence per-repo notify with `dataclasses.replace` (2242),
apply the drain copy (2244), resolve runtime paths (2245), decide the retirement
disposition (2249), take the per-repo supervisor lock without blocking (2258), build the
client and the app (2275-2283), submit the Lane body (2285-2300), and release the lock by
hand if construction fails (2301-2303). The reap sweep repeats the same stack without
the lock at `src/charlie_work/fleet_lanes.py:245-287`. `fleet status`
(`src/charlie_work/fleet_status.py:83-86`) and the two queue commands
(`src/charlie_work/cli.py:1443-1472` and from 1482) are three more copies, and the
api-worker report, the allocation and autoscale prologues, the snapshot, the live-count
walker and `ci_fleet_env_strip` carry config-only variants.

The registry is a raw dict read through a private loader. `_load_registry`
(`src/charlie_work/fleet_registry.py:79-97`) collapses a missing, a corrupt and a
non-mapping file into the same empty registry, but returns a dict whose `repos` is not a
mapping as is. Callers compensate one by one: `src/charlie_work/ci_fleet_env_strip.py:60-75`
adds its own warning, and `fleet_loop` passes a fail-closed key set to the health
baseline GC (`fleet_dispatch.py:2460-2478`) because an empty registry cannot be told
apart from an unreadable one.

The copies differ, partly on purpose. `fleet_loop` reports a missing root as a stale
entry into the fleet events.db (`fleet_dispatch.py:2185-2222`); the reap sweep stays
silent (`fleet_lanes.py:257-261`); the snapshot keeps going with config None; the
live-count walker requires `.git` and a state dir and drops retired repos. The read-only
commands call `load_layered_config(repo_root, None, ...)` and build the app without
`fleet_dir_override` (`fleet_status.py:83-86`, `cli.py:1466-1469`). Because `touch_repo`
always records `config_path` as `repo_root / orchestrator.config.yaml`
(`fleet_registry.py:256-259`), that drift is invisible unless fleet.json was hand-edited.

Test cost. I count 629 dotted-string patch sites on `charlie_work.fleet_dispatch.<name>`
in the tests: `load_layered_config` 117, `try_acquire_supervisor_lock` 79, `GitHub` 60,
`_load_registry` 47 (in 16 test files, all `return_value`), `runtime_paths` 46,
`OrchestratorApp` 45. The first two are dual-use: `run_fleet_supervise` calls them for
the global layer and the fleet-supervisor lock, and about 132 of those sites belong to
the supervisor side. The same names are patched again on `fleet_lanes` and
`fleet_status`, and production code bends to the patches: the isinstance check at
`fleet_lanes.py:105-119` exists because the suite patches `fleet_dispatch.GitHub` with a
MagicMock. The Lane body `_run_fleet_repo_lane` takes 12 parameters
(`fleet_lanes.py:63-77`) and has one caller.

Concrete defects found:

- **A rootless entry means the process cwd.** `Path(entry.get("repo_root") or "")` is
  `Path(".")`, and `is_dir()` is True. Confirmed by reading and by running that
  expression; not by a failing test. Eight sites: `fleet_dispatch.py:463, 529, 674, 917,
  2185, 2623`, `fleet_lanes.py:257`, `fleet_status.py:126`. The behaviour is pinned as
  intended by `tests/test_fleet_dispatch_api_worker.py:370-395`, so changing it is an
  operator decision.
- **The queue commands raise TypeError on a null root**, outside their except tuple:
  `Path(entry.get("repo_root"))` at `cli.py:1462` and `1501`. Confirmed by reading.
- **A relative `config_path` has two meanings.** `repo_retirement.entry_is_retired`
  anchors it at `repo_root` (`src/charlie_work/repo_retirement.py:113-131`); the loaders
  pass it as given, so it resolves against the cwd (`fleet_dispatch.py:2229-2234`).
  Confirmed by reading.
- **The blank state dir has the same cwd fallback** in the live-count walker
  (`fleet_registry.py:375-382`), which feeds fleet caps. Confirmed by reading.

## 3. What already exists

- `fleet_registry._iter_registered_repo_contexts` is a shared walker for the live-count
  callers only. Its body bakes in policy (`.git`, state dir, retired exclusion), which is
  why only three callers adopted it. It shows what this design must not repeat.
- `global_config.load_fleet_global_config` is already the single owner of the global
  layer's fallback; the supervisor side keeps it.
- `fleet_registry_touch.py` and `fleet_live_counts.py` are ratchet-driven verbatim
  moves, not deepening.
- The budget emitter `github_transport.budget_pass.emit_github_budget_pass` already
  returns False for a client with no guarded transport
  (`src/charlie_work/github_transport/budget_pass.py:55-63`), so a stub client costs
  nothing.
- Exemplars to copy: `merge_path/` (gather, pure decide over frozen facts, apply shell
  with a small ports value; its `ports.py` is the late-binding precedent),
  `supervise_loop.run_supervise_relaunch_loop` (inject the effectful callable),
  `fleet_health_baseline` (pure function with a thin stateful wrapper), and the
  `github_client_for(github=GitHub)` choice point.
- Issues named in the code this touches: #1372 (stale entries), #1832, #1934 (pool),
  #1948 (in-lane deadline), #2142 (completion-order harvest), #2439 (budget accounting),
  #2754 (retirement), #3141 (lock-free census). None is about this restructuring.

## 4. Goals and non-goals

**Goals**

- One reader of fleet.json that hands out typed registered repos with an explicit load
  status, and one correct call to load a registered repo's layered config.
- Failures come back as named reasons; each caller keeps its own policy.
- One Lane opener for the Fleet pass and the reap sweep. The open Lane owns budget
  emission and lock release.
- `fleet_loop` scheduling tests run on a temp-dir fleet.json and a scripted opener, with
  no string patches.
- Every behaviour change is its own step, with operator sign-off.

**Non-goals**

- The scheduler and typed pass outcome (the neighbouring candidate). The opener is
  shaped so that work can use it, nothing more.
- Read-only fleet commands as Lanes. They are not part of a Fleet pass.
- The supervisor's own lock and global config load, the prologues' client construction,
  `run_allocation_pass_with_ci_fleet_guard`, and anything in `ci_fleet`.
- Registry writes (`touch_repo`, `_touch_registry_last_seen`,
  `_prune_stale_registry_entries`). They keep the raw read-modify-write under
  `state_lock`.
- Unifying the two retirement derivations.
- The merge preflight hook, the dashboard sources reader and the foreman readers.

## 5. Designs considered

**Minimal.** Two entry points in existing modules: `read_fleet_registry` in
`fleet_registry.py` and `open_lane` in `fleet_lanes.py`, with no new src module. It has
the smallest interface and the clearest deletion-test win. As drawn it could not run the
Lane body: the Lane lacked the effective config, the client and the fleet state path;
the opener had an undeclared injection seam; a `reap_only` boolean admitted meaningless
combinations; `load_config()` was memoized and `retired` did file I/O on attribute
access, both hidden state on a frozen value; and one step bundled the opener, the
`fleet_loop` rewire, the Lane body signature and the guard rewrite. Its interface shape,
its policy-only `LanePolicy`, and its "registry and opener write no policy events" rule
are grafted.

**Migration (chosen as the base).** A strangler: typed registry in a new root module
re-exported from `fleet_registry`, an opener with Real and Fake, a strict late-bound
ports value so existing patches keep intercepting, and a final step that removes the
transitional names. It ranked first because it splits the opener, the Lane body and the
`fleet_loop` rewire into separate steps and keeps every existing patch site
intercepting until its file is rewritten. Its required fixes are applied below: the Lane
carries its own `gh` and effective config; per-repo containment around `submit` is kept;
`resolve()` with four flags, `RepoResolution` and `require_root` are dropped in favour of
plain facts; the census is replaced by a named file list; a missing late-bound name is a
hard error; the collect-only gate is handled; the blank `state_dir` change is its own
step; the guard update lands with the move.

**House.** Pure model plus gather module for the registry, a `fleet_lane/` package with
a pure `decide_lane` table, ports and opener. It had the best gate discipline and the
best parser, but the widest type surface (about a dozen new types), a missing
`github_client_for` port, a step order that would not import, an unannounced deny-path
change in the merge preflight hook, and a package name beside `fleet_lanes.py`. Grafted:
the pure `parse_registry(text)`, collect-only gate discipline, the single-reader AST
guard, and two characterizations nobody had (lock re-acquirable after every skip path; a
lock-held skip still feeds the raw config and the retired flag onward).

## 6. Recommended design

### 6.1 Placement

- `src/charlie_work/registered_repos.py` (new, package root): the pure parse, the typed
  values and the one status-bearing read. `fleet_registry.py` re-exports the public
  names, so "the Fleet registry is the one reader" holds at the import path callers use.
  The code cannot live in `fleet_registry.py` itself: that file is 772 lines and the cap
  is 800 (`scripts` ratchet `FILE_SIZE_CAP = 800`). `registered_repos` must not import
  `workflow`, because `src/charlie_work/workflow.py:38` imports from `fleet_registry`.
- The opener, `Lane`, `LanePolicy`, `LaneSkipped` and the ports value go into the
  existing `src/charlie_work/fleet_lanes.py` (420 lines, about 600 after), which already
  owns the Lane body and the reap sweep and already imports `workflow`. No module named
  beside it, no new package.
- Nothing goes under `orchestration/`, so nothing is auto-installed on `OrchestratorApp`.
- The scripted opener lives in `tests/_fleet_dispatch_fixtures.py`.

### 6.2 Piece one: the Fleet registry

```python
# src/charlie_work/registered_repos.py
class RegistryLoad(StrEnum):
    OK = "ok"; EMPTY = "empty"; MISSING = "missing"; UNREADABLE = "unreadable"

class UnresolvedReason(StrEnum):
    NO_REPO_ROOT = "no_repo_root"            # absent, null or blank
    REPO_ROOT_MISSING = "repo_root_missing"  # recorded, not a directory
    CONFIG_ERROR = "config_error"

@dataclass(frozen=True)
class Unresolved:
    reason: UnresolvedReason
    detail: str                                             # the path, or "ConfigError: ..."
    error: Exception | None = field(default=None, compare=False)

@dataclass(frozen=True)
class RegisteredRepo:
    key: str                          # nameWithOwner
    repo_root: Path | None            # None when unrecorded; never the cwd
    state_dir: Path | None            # None when unrecorded
    config_path: Path | None          # as recorded (see step 14 for anchoring)
    recorded_retired: bool            # the persisted flag
    last_seen: str                    # "" when never seen
    fleet_dir_override: str | None    # which fleet this entry was read from

    def load_config(self, *, load: ConfigLoader = load_layered_config
                    ) -> OrchestratorConfig | Unresolved:
        """load(repo_root, config_path, fleet_dir_override=...). No caching.
        `load` is transitional (step 13 deletes it)."""

    def read_retired(self) -> bool:
        """fleet.retired from the repo's own config file, read now; the recorded
        flag when unreadable; False with no root (entry_is_retired's rule)."""

@dataclass(frozen=True)
class FleetRegistry:
    path: Path
    load: RegistryLoad
    detail: str                              # why UNREADABLE, else ""
    repos: tuple[RegisteredRepo, ...]        # file order
    malformed_keys: tuple[str, ...] = ()     # non-mapping entries, dropped

    def get(self, key: str) -> RegisteredRepo | None: ...
    def select(self, keys: tuple[str, ...] | None = None) -> tuple[RegisteredRepo, ...]:
        """_select_repos's rule: a non-empty tuple is exactly those keys in that
        order (unknown dropped); None or () is every repo, oldest last_seen first,
        never-seen last. Pure; mutates nothing."""

def parse_registry(text: str | None, *, path: Path, fleet_dir_override: str | None,
                   read_error: str | None = None) -> FleetRegistry: ...   # pure
def read_fleet_registry(fleet_dir_override: str | None = None) -> FleetRegistry:
    """One lock-free read of fleet.json, then parse_registry. Never raises."""
```

Hidden behind it: where fleet.json lives, the entry's string keys and their null and
blank traps, the three failure shapes, the selection order including the empty-tuple
rule, the one correct layered load, and the repo-layer retirement derivation. Not
hidden, on purpose: whether a missing root is stale, silent or an error row; whether a
repo needs `.git` or an existing state dir. Those are a line or two of each caller's own
code over plain fields.

### 6.3 Piece two: the Lane opener

```python
# src/charlie_work/fleet_lanes.py
class LaneMode(StrEnum):
    PASS = "lane"     # Fleet pass: lock taken, retirement disposition applied
    REAP = "reap"     # reap sweep: no lock, retired repos skipped before config
                      # the value is the budget pass_kind

@dataclass(frozen=True)
class LanePolicy:
    mode: LaneMode
    dry_run: bool = False
    drain: bool = False          # PASS only
    ignore_pause: bool = False   # PASS only

class LaneSkip(StrEnum):
    STALE = "stale"
    RETIRED = "retired"                        # REAP: retired, never loaded
    RETIRED_QUIESCENT = "retired_quiescent"    # PASS
    LOCK_HELD = "supervisor_lock_held"
    OPEN_FAILED = "open_failed"                # config, paths, client or app raised

@dataclass(frozen=True)
class LaneSkipped:
    repo: RegisteredRepo
    reason: LaneSkip
    unresolved: Unresolved | None = None                          # with STALE
    error: Exception | None = field(default=None, compare=False)  # with OPEN_FAILED
    raw_config: OrchestratorConfig | None = None   # if the open got that far
    retired: bool | None = None                    # set where today's disposition ran

class Lane:
    """A resource handle, not a value object. Opened on the calling thread,
    closed on the pool thread, exactly once."""
    repo: RegisteredRepo
    app: OrchestratorApp
    gh: GitHubLike                     # the client the opener built; budget is read here
    config: OrchestratorConfig         # effective: notify off, drain applied
    raw_config: OrchestratorConfig
    retired: bool                      # True: wind-down only
    policy: LanePolicy
    fleet_state_path: Path

    def close(self) -> None:
        """emit_github_budget_pass(self.gh, ...), then release the lock if held.
        Idempotent; never raises; releases even if emission raised."""
    def __enter__(self) -> "Lane": ...
    def __exit__(self, *exc: object) -> None: ...
    @classmethod
    def adopt(cls, repo, app, gh, config, *, policy, fleet_state_path,
              lock=None, retired=False, raw_config=None) -> "Lane": ...

@dataclass(frozen=True)
class LanePorts:
    load_layered_config: Callable[..., OrchestratorConfig]
    runtime_paths: Callable[..., RuntimePaths]
    github_client_for: Callable[..., GitHubLike]
    GitHub: type
    OrchestratorApp: Callable[..., OrchestratorApp]
    try_acquire_supervisor_lock: Callable[[Path], Any | None]

REAL_LANE_PORTS: LanePorts
def late_bound_ports(module: str) -> LanePorts:
    """Transitional. Each field resolves <module>.<name> at call time; a missing
    name raises AttributeError, never falls back to the real one."""

LaneOpener = Callable[[RegisteredRepo, LanePolicy], "Lane | LaneSkipped"]
def open_lane(repo: RegisteredRepo, policy: LanePolicy, *, fleet_state_path: Path,
              ports: LanePorts = REAL_LANE_PORTS) -> Lane | LaneSkipped:
    """Never raises Exception. Order: REAP retired check; root check; config;
    raw config kept; notify silenced; drain; runtime_paths; PASS retirement
    disposition (retired_pass_disposition, unchanged); PASS lock; client; app.
    A failure after the lock releases it before returning OPEN_FAILED."""

def _run_fleet_repo_lane(lane: Lane, *, work_only: bool, limit: int | None,
                         merge: bool | None, ensure_labels: bool,
                         deadline_exceeded: Callable[[], bool] | None = None
                         ) -> CommandResult: ...      # was 12 parameters

def fleet_loop(..., lane_opener: LaneOpener | None = None) -> CommandResult: ...
```

The Lane body reads `lane.config`, never `app.config`: today it takes the config
separately (`fleet_lanes.py:63-77`) and its direct tests pass a real config next to a
MagicMock app. Close emits against `lane.gh`, never `app.gh`: the reap sweep emits
against the client it built (`fleet_lanes.py:287`), and
`tests/test_github_budget_accounting.py:446-469` depends on that, with an app whose `.gh`
is a different object. The opener and the registry write no events; stale, lock-held,
lane-error and reap events stay in the callers.

### 6.4 Call sites before and after

`fleet_loop`, the per-repo block at `fleet_dispatch.py:2181-2323`. Before: the inline
protocol listed in section 2. After:

```python
opener = lane_opener or partial(open_lane, fleet_state_path=fleet_state_path,
                                ports=late_bound_ports(__name__))
policy = LanePolicy(LaneMode.PASS, dry_run=dry_run, drain=drain, ignore_pause=ignore_pause)
for repo in selected:                                  # registry.select(repos)
    ...deadline and pool-slot checks unchanged...
    repo_lane_start = pass_clock()
    opened = opener(repo, policy)
    if isinstance(opened, LaneSkipped) and opened.reason is LaneSkip.STALE:
        ...stale result, stale_keys, fleet_registry_stale_entry event (block unchanged)...
        continue
    touched_repo_keys.append(repo.key)                 # same point as today
    if opened.raw_config is not None:
        loaded_configs[repo.key] = opened.raw_config
    if opened.retired is not None:
        retired_by_key[repo.key] = opened.retired
    if isinstance(opened, LaneSkipped):
        ...RETIRED_QUIESCENT, LOCK_HELD (same result and attention event),
           OPEN_FAILED -> _record_repo_lane_error(repo, opened.error); elapsed line...
        continue
    try:
        future = lane_pool.submit(_run_fleet_repo_lane, opened, work_only=work_only,
                                  limit=limit, merge=merge, ensure_labels=ensure_labels,
                                  deadline_exceeded=_deadline_exceeded)
    except Exception as exc:                           # today's containment at 2301-2308
        opened.close()
        _record_repo_lane_error(repo, exc)
        continue
    outstanding[future] = (repo, repo_lane_start)
```

Read-only command, `cli.run_fleet_review_queue` (`cli.py:1452-1472`). It does not open a
Lane and keeps its own construction and its own names:

```python
for repo in read_fleet_registry(args.fleet_dir).select():
    if repo.read_retired():                            # issue #2754
        continue
    try:
        config = repo.load_config(load=load_layered_config)
        if isinstance(config, Unresolved):
            if config.error is not None:
                raise config.error                     # same except tuple as today
            raise RepoNotFoundError(f"Repo root does not exist: {config.detail}")
        ...runtime_paths, github_client_for, OrchestratorApp exactly as today...
    except (RepoNotFoundError, ConfigError, GitHubError, OSError) as exc:
        errors.append({"repo_key": repo.key, "error": str(exc)})
```

## 7. Dependency strategy

- **fleet.json and config files:** local-substitutable. `parse_registry` is pure and
  table-tested on strings; `read_fleet_registry` and `load_config` run on temp dirs via
  the existing `_make_fleet_json` helper. No port, no fake.
- **Per-repo supervisor lock:** local-substitutable. Opener tests use the real
  byte-range lock under `tmp_path`; scheduling tests never touch a lock because the
  scripted opener builds `Lane.adopt(..., lock=None)`.
- **GitHub and OrchestratorApp:** behind the one new seam, the `LaneOpener` callable.
  Real is `open_lane`; the fake is a few lines in `tests/_fleet_dispatch_fixtures.py`.
  Inside the opener the existing choice point `github_client_for(github=...)` is reused.
- **Transitional late binding:** `late_bound_ports("charlie_work.fleet_dispatch")` for
  the Fleet pass and `("charlie_work.fleet_lanes")` for the reap sweep, the
  `merge_path/ports.py` pattern, strict on missing names. `RegisteredRepo.load_config`
  takes `load=` for the same reason. Both are deleted in step 13.
- **Live work for retirement:** the existing `repo_retirement.retired_pass_disposition`
  and the existing Host port and `fake_host` fixture. Reused, not duplicated.
- **Clock:** none in either piece. `pass_clock`, `now` and the deadline predicate stay
  with the callers.
- **Events:** callers keep `log_event` with their existing write-gate-exempt markers or baselined raw sites
  (ADR-0005 dual write unchanged). New code calls no gated primitive.
- **ci_fleet:** untouched. Only the registry walk that picks the allocation prologue's
  gh anchor directory changes type.

## 8. Testing

**Characterization first (no src change).**

- `tests/test_fleet_registry_caller_policies.py`, patch-free on a temp-dir fleet.json:
  `fleet_loop` on a missing root (ok result with `stale` and `pass_skipped`, key in
  `data["stale"]`, one `fleet_registry_stale_entry` in the fleet events.db, nothing
  created under the dead state dir, `last_seen` not bumped); the reap sweep's silent skip
  for a stale and for a retired entry, with retirement checked before the root
  (`fleet_lanes.py:251-261`); the snapshot keeps a repo whose config fails; the live-count
  retired exclusion by reference to `test_non_quiescent_retired_repo_is_excluded_from_fleet_caps`
  (`tests/test_fleet_repo_retirement.py:562`). Pins of current quirks, each flipped by its
  own step: rootless means cwd, blank state dir, relative `config_path` resolved two
  ways, a non-mapping `repos`, the queue commands' TypeError.
- Extend `tests/test_fleet_repo_retirement_integration.py`, which already drives a real
  `fleet_loop` with a real local-issues app, into a disposition table for the open rows:
  stale, config error, runtime_paths error, retired and quiescent, retired with live work,
  lock held, client error, app error, opened. Per row: presence in `data["repos"]`, the
  attention event, `last_seen` bump, raw config reaching the api-worker report, the
  retired flag persisted, the lock re-acquirable afterwards, budget row emitted.
- A parity test: `FleetRegistry.select` equals `_select_repos` over the same registry,
  including `()`, entries without `last_seen`, and unknown keys.

**New tests at the new interface.**

- `tests/test_registered_repos.py`: the `parse_registry` status matrix and
  `malformed_keys`; null, blank and absent roots give None; `select`; `load_config`
  honours `config_path` and the fleet layer, returns each `Unresolved` reason and never
  re-reads implicitly; `read_retired` with the recorded fallback and the no-root rule.
- `tests/test_fleet_lane_open.py`, real opener, real lock, local-issues backend, ports
  passed explicitly: PASS Lane has notify off and the drain copy; a second open is
  LOCK_HELD until close; close emits one row with the right `pass_kind` against
  `lane.gh`, then releases, idempotently, also when emission raises; REAP never probes
  the lock (moved from `tests/test_fleet_dispatch_concurrency.py:558`) and skips retired
  before loading; OPEN_FAILED carries the error and leaves the lock free; the call shapes
  existing tests read (config as `call_args.args[2]`, `ignore_pause` keyword,
  `GitHub(repo_root=, runtime=, dry_run=)`) are preserved.
- A single-reader AST guard, with an explicit allowlist for the direct readers this design leaves alone (`merge_preflight_hook.py`, `dashboard/sources.py`, `foreman/collect.py`) and for readers not yet converted when it lands (fleet_loop, the reap sweep, `_prune_stale_registry_entries`), each entry removed by the step that converts it: otherwise only `registered_repos.py`, `fleet_registry.py` and
  `fleet_registry_touch.py` read fleet.json; only `open_lane` and the three read-only
  commands build an app from a registered repo.

**Existing tests and their patch sites.**

- Never touched (about 380): the supervisor collaborators (`fleet_loop`, `self_deploy`,
  `probe_fleet_watchdog`, `emit_digest` and the rest), the roughly 132 supervisor-side
  `load_layered_config` and `try_acquire_supervisor_lock` sites in the
  `test_fleet_dispatch_supervise_*` family, `test_fleet_dispatch_supervisor_lifecycle.py`, `test_fleet_dispatch_boot_sync_repair.py`, `test_fleet_pause.py`,
  `test_fleet_stop_supervisor_drain.py` and `test_foreman_pass_spawn.py`, and the
  prologue `GitHub` sites in `test_fleet_dispatch_allocation.py` (but its autoscale `_load_registry` test moves with step 9(a)),
  `test_capacity_starvation_escalation.py`, `test_fleet_dir_virtualization.py`.
- Keep intercepting through the transition, then rewritten one file group per PR (about
  200 lane-side sites on the five names plus the 47 `_load_registry` sites, and the
  `fleet_lanes.*` sites): the `test_fleet_dispatch_loop*` files, `_concurrency`,
  `_deadline`, `test_fleet_lane_overrun.py`, `test_fleet_repo_retirement.py`,
  `test_issue_1372_fleet_registry_stale.py`, `test_fleet_stop.py`,
  `test_fleet_pause_launch_override.py`, `test_github_budget_fleet_wiring.py`,
  `test_harness_auth_fleet_wiring.py`, `test_config_deprecations_wiring.py` (its fleet_loop test only), `test_fleet_dispatch_notify_freshness.py`,
  `test_fleet_dispatch_api_worker.py`. Constructor-argument assertions move to
  `tests/test_fleet_lane_open.py` under the same leaf names.
- The 9 direct Lane-body calls (`tests/test_fleet_lane_deadline.py` x5,
  `test_fleet_lane_deadline_refusal.py` x2, `test_github_budget_accounting.py`,
  `test_budget_governor_2442.py`) switch to `Lane.adopt` in step 10 and keep their
  mocked app.
- Must stay as is: `fleet_lanes.GitHub` patched for the config-retirement sweep (not a
  Lane), and the `cli.github_client_for` and `cli.OrchestratorApp` patches that serve the
  single-repo `cli.build_app`.
- Patch sites a dotted grep misses: object-style patches in
  `tests/test_github_budget_accounting.py:465-468`, `test_issue_1941_fleet_status_fanout.py`
  and `test_dashboard_now_model.py`, and the f-string `cli.*` patches in
  `test_fleet_dir_flag_registry.py`. They are on the named file list in step 12.
- Collect-only gate: relocated tests keep their leaf names in a sibling file; true
  deletions go in a separate PR that asks the operator for the exemption label.

## 9. Migration plan

1. **Pin caller policies and quirks.** Files: `tests/test_fleet_registry_caller_policies.py`.
   Behaviour change: none. Gates: collect-only (added).
2. **Pin the lane-open disposition table** by extending
   `tests/test_fleet_repo_retirement_integration.py`; add the select parity test.
   Behaviour change: none. Gates: collect-only.
3. **Behaviour change: a non-mapping `repos` is an empty registry.** One branch in
   `_load_registry` so the old loader and the typed reader agree; flip the pin. Files:
   `fleet_registry.py`, the step-1 test. Behaviour change: readers see zero repos instead
   of crashing later; a writer starts such a file fresh, as it already does for corrupt
   JSON. Gates: `fleet_registry.py` stays under 800.
4. **Typed registry lands, additively.** Files: new `registered_repos.py`,
   `fleet_registry.py` (re-exports), `tests/test_registered_repos.py`; first consumers
   `registered_state_dirs`, `managed_repo_names`, `managed_repo_roots`. Behaviour change:
   none. Gates: dormant-module test (src importer in the same PR); write-gate (no gated
   calls); `fleet_registry.py` shrinks.
5. **Behaviour change: a rootless entry is never the cwd.** The eight sites plus
   `cli.py:1462` and `1501`; flip the pins including
   `tests/test_fleet_dispatch_api_worker.py:370-395`. Behaviour change: stale in
   `fleet_loop` (and prunable after grace), skipped by the sweep, report, prologues and
   snapshot, stale in `fleet status`, an error row in the queue commands. Gates: line
   neutral in `fleet_dispatch.py` (4026 of 4200) and `cli.py` (1949 of 2000).
6. **Behaviour change: a blank `state_dir` in the live-count walker is skipped and
   reported.** Files: `fleet_registry.py`, its test. Alone, because it feeds fleet caps
   under the fleet launch lock (#3141); `tests/test_issue_3141_fleet_census_lock_free.py`
   must stay green.
7. **Read-only commands read typed repos.** `fleet_status`, the two queue commands and
   the sibling-clone guard use `read_fleet_registry`, `select`, `read_retired`,
   `load_config(load=load_layered_config)`; app construction stays inline. Update the
   retirement guard (`tests/test_fleet_repo_retirement_guard.py`) in the same PR to accept
   `.read_retired()` and `select`, with a mutation check. Behaviour change: none.
8. **Behaviour change: read-only commands honour `config_path` and pass
   `fleet_dir_override` to the app.** Files: `fleet_status.py`, `cli.py`, one pin test.
9. **Config-only walkers move onto the typed registry, in two PRs.** (a) `fleet_dispatch`:
   api-worker report, allocation anchor walk, autoscale walk, snapshot,
   `_fleet_has_configured_repos`, baseline GC (passes None unless `load` is OK), each
   keeping its own containment and passing its own `load_layered_config`. (b)
   `_iter_registered_repo_contexts` and `count_fleet_runners` keep their signatures and
   their loaded-config retirement rule; `ci_fleet_env_strip` (function-local imports,
   `fleet_provider_key_names` (called with no arguments by `ci_fleet`, with `fleet_dir_override` by tests)), `doctor`, `config_retirement_sweep`,
   `dashboard/serve`. Behaviour change: none. Gates: ADR-0002 (`run_allocation_pass_with_ci_fleet_guard`
   untouched); add the single-reader guard.
10. **The Lane body takes a Lane.** Add `Lane` and `Lane.adopt`; `fleet_loop` still does
    its inline prep and wraps the result with `Lane.adopt`; update the 9 direct callers.
    Behaviour change: none. Gates: declared rewrite, AST-equivalence advisory.
11. **Opener lands; the reap sweep opens through it.** Add `LanePolicy`, `LaneSkipped`,
    `LanePorts`, `late_bound_ports`, `open_lane`, `tests/test_fleet_lane_open.py`. The
    sweep uses `late_bound_ports("charlie_work.fleet_lanes")` and keeps its own events
    and markers. Retirement-guard evidence for the sweep moves in the same PR. Behaviour
    change: none. Gates: `fleet_lanes.py` about 520; write-gate unchanged.
12. **`fleet_loop` opens through the opener.** Replace the inline prep with the block in
    6.4, keep containment around `submit`, add `lane_opener`. In the same PR move the
    guard's `REQUIRED_EVIDENCE` for `fleet_loop` to `open_lane` and update
    `test_scan_sees_the_known_lane`, with a mutation check. `retired_pass_disposition`
    stays (the opener calls it), so `tests/test_fleet_repo_retirement_integration.py`
    keeps importing it. Behaviour change: the unreachable submit-failure edge now records
    a zero-spend budget row. Gates: `fleet_dispatch.py` loses about 70 lines; write-gate
    baseline 11 holds (the stale `log_event` stays). Schedule alone on `fleet_dispatch.py`.
    Then, test-only, one file group per PR, convert the named file list in section 8
    (including the object-style and f-string sites) to a temp-dir fleet.json plus
    `scripted_lanes`; warn each Worker that a real fleet.json makes the config-retirement
    sweep run per repo, so stub it where needed. Deletions go in a separate PR with the
    exemption.
13. **Remove the transition.** When the named file list is done: defaults become
    `REAL_LANE_PORTS` and `read_fleet_registry`; delete `late_bound_ports`, `load=`,
    `_select_repos` and `mark_selection_retired` after converting their direct tests
    (`tests/test_fleet_repo_retirement.py:463, 504, 632`,
    `tests/test_fleet_dispatch_deadline.py:213`, the module-level `_select_repos` import and `SELECTORS` set in `tests/test_fleet_repo_retirement_guard.py`, and the `_select_repos` tests in
    `tests/test_fleet_dispatch_helpers.py`); drop the patch-only imports in `fleet_lanes`
    and the MagicMock comment at `fleet_lanes.py:112-118`. Behaviour change: none.
    `fleet_dispatch` keeps `GitHub`, `runtime_paths`, `load_layered_config`,
    `try_acquire_supervisor_lock` for the supervisor and the prologues.
14. **Behaviour change, only if approved: anchor a relative `config_path` at
    `repo_root`** inside `RegisteredRepo` (read path only, never written back), so the
    loader and `entry_is_retired` agree. Some fixtures with a relative path start reading
    a config file they ignored.
15. **Move `_prune_stale_registry_entries` next to `_touch_registry_last_seen`** in
    `fleet_registry_touch.py`. Verbatim (AST-equivalence gate). Its `save_state` call
    moves the write-gate count out of `fleet_dispatch.py`'s baseline of 11; `fleet_registry_touch.py`
    has no baseline and is held to 0, so either add the entry or mark the call exempt as
    its sibling is. Refresh the file-size ratchet.

## 10. Invariants and decision records

- Frozen dataclasses: every new value type is frozen. `Lane` is a resource handle and
  says so. `RegisteredRepo` holds no cache; I/O happens only in explicit calls.
- Atomic writes: no new writer; the three registry writers keep `state_lock` and
  `save_state`.
- State in labels plus state.json: untouched.
- Events: callers keep `log_event` (ADR-0005 dual write); the opener writes none.
- Label strings: none introduced.
- Runner allocation stays in `ci_fleet` (ADR-0002, CLAUDE.md): only which registered
  directory the prologue's gh runs in is read through the typed registry.
- `EXIT_RESTART_REQUESTED` (ADR-0004): not touched; `run_fleet_supervise` and the child
  argv are unchanged, and `fleet_loop`'s new keyword is optional.
- Adapters and errors as values: no Worker launch here; the opener returns failures as
  `LaneSkipped`.
- ADR-0008 (dashboard read-only) and ADR-0010 (foreman a client) hold; neither is
  converted.
- A new ADR may be wanted for the Lane opener seam (open question).
- CONTEXT.md additions proposed: Fleet registry, Registered repo, Stale entry, Retired
  and wind-down, Reap sweep, Lane opener. CONTEXT.md defines a Lane as "one repo's share
  of a fleet pass"; the reap sweep is not part of a Fleet pass, so `LaneMode.REAP` needs
  either a wider definition or its own term.

## 11. Risks, and the argument for leaving this alone

- Step 12 rewrites the most incident-prone block in the file (#1372, #1832, #1934,
  #2142, #2754). The ordering facts (touched before config, raw config before the notify
  replace, retired recorded before the lock probe, release on construction failure,
  containment around `submit`) are carried on `Lane` and `LaneSkipped` and pinned by
  step 2; a thin table lets a regression through.
- The late binding is the "seam held open for string patches" pattern. The repo already
  has such seams that never closed (`acquire=` in `worker_launch_gate`). A named file
  list makes the remaining work visible; it does not force it.
- The retirement guard is AST-shaped around the names being removed. Each edit must ship
  with a mutation check or it goes vacuous.
- Ordered `side_effect` lists on patched classes depend on the opener calling the names
  in today's order and count.
- A real fleet.json in tests makes every in-process reader see the repos, including the
  config-retirement sweep and live counts.
- Lock lifetime: the Lane is opened on the calling thread and closed on a pool thread;
  the no-`cancel_futures` rule at `fleet_dispatch.py:2338-2341` is what guarantees close
  runs, and any future scheduler must keep it.
- Concurrent work on `OrchestratorApp` construction (the Mikado program) conflicts with
  step 12.

**The strongest argument for leaving this alone** (from the adversarial review): the
patch stack is ugly but it is stable and cheap to copy, and it has not stopped a long
run of incident fixes (#1372, #1832, #1934, #1948, #2142, #2754) from landing with
regression tests. Those tests are the only record of several production outages, and
about 300 patch sites in roughly 30 files would have to be rewritten against a fake,
which is exactly where pinned behaviour gets lost. The copies also diverge for real
reasons, so a single reader risks either a wide interface with policy flags or a quiet
behaviour change in one of ten walkers (the live-count walker's retired-repo exclusion
changes fleet caps). `fleet_dispatch.py` is at 4026 of a 4200 mark, so nothing is forcing
the move yet, and the Mikado program is still changing how `OrchestratorApp` is
assembled.

## 12. Open questions for the operator

1. Should a rootless registry entry stop meaning the cwd (step 5), reversing the pin in
   `tests/test_fleet_dispatch_api_worker.py:370-395` and making such entries prunable?
2. Should a blank `state_dir` in the live-count walker stop meaning the cwd (step 6)?
3. Should a relative `config_path` anchor at `repo_root` everywhere (step 14), read-only?
4. Should the read-only fleet commands honour `config_path` and `fleet_dir_override`
   (step 8)?
5. Should a non-mapping `repos` become an empty registry for every reader and writer
   (step 3)?
6. CONTEXT.md: accept the six new terms? May Lane cover the reap sweep, or does it need
   its own term?
7. Collect-only gate: will you apply the exemption label for the separate deletion PRs?
8. Is the transitional late binding acceptable, and who owns step 13?
9. Unify the two retirement derivations later, or leave them?
10. Sequencing against the Mikado program and the scheduler candidate; is an ADR wanted
    for the opener seam?
11. Should a failed open release the lock on `BaseException` too, or stay at `Exception`
    as today?
12. Should the merge preflight hook, dashboard sources and foreman readers ever adopt
    `parse_registry`?
