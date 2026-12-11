# Retiring the legacy gh-argv edge on the GitHub client: Design

**Status:** Approved by the Operator on 2026-12-11, as amended by the [decision register](2026-12-11-deepening-decisions/gh-argv-edge.md). Where this document and the register differ, the register wins. The migration plan is filed as issues: see [the step list](2026-12-11-deepening-decisions/steps.md#gh-argv-edge), which also says which steps an earlier defect fix already delivered, which were dropped and which sit behind a gate. Steps 8 to 15 sit behind a gate; the edge-client ADR is number 0013; retiring the gh-shaped `GitHubRunResult` is recorded in the survey index as a separate candidate.

## 1. Status

Approved on 2026-12-11; see the status line at the top. The steps of section 9 are filed as issues.

## 2. Problem

`GitHubLike.run(argv, json_output, allow_failure, long_call)` is the last untyped member of
the GitHub client. Since ADR-0006 nothing executes the argv. `GitHub.run` only calls
`run_legacy` (src/charlie_work/github.py:318-338). `run_legacy` does three things. It
reverse-parses the argv into a Request through a closed table, and anything the table does not
model raises `unsupported argv for GitHub.run`. It sends the request through the guarded
transport. It then renders the typed outcome back into one of four shapes: parsed JSON, a
stripped string, a `GitHubRunResult`, or a raised `GitHubError`
(src/charlie_work/github_capabilities/legacy_run.py:37-73). A mutating request under dry-run
gets a fifth shape before the transport is involved: `[]` or the string `"DRY-RUN: gh ..."`
(legacy_run.py:51-52). The guard already suppresses the same mutation and answers it with a
`Response(200, (), "", "dry_run")` (src/charlie_work/github_transport/guarded.py:418-421), so
that string exists only to keep the old return contract.

The table's own docstring calls it "an edge adapter for old callers, not the contract: the table
only shrinks" (src/charlie_work/github_transport/legacy_argv.py:1-27). It is 376 lines.
`ROW_COUNT = 5` pins it (tests/test_github_transport_legacy_argv.py:24). That ratchet counts
request types, not parsers, so deleting the rerun and cancel parser does not lower it (the
comment at :20-23 says the run mutations share the GET row's type).

What callers pay today:

- **Return-shape ladders.** `aggregate_job_heal._rerun_failed_jobs` branches three ways on one
  result: `GitHubRunResult`, `str` ("the dry-run echo"), or anything else
  (src/charlie_work/aggregate_job_heal.py:255-264). The same ladder appears at
  pr_body_closing_autofix.py:235, workflow.py:2926 and orchestration/misc_checks.py:466.
  Cancel uses a two-way variant at github.py:710 and main_ci_reclaim.py:433-440, and there
  "`cancel_result is not None`" means success because the dry-run string is truthy. The survey
  counted 23 `isinstance(..., GitHubRunResult)` checks in src outside github_capabilities.
- **Production code shaped by fakes.** `get_github_issue_dependencies` has a branch for
  "Legacy FakeGitHub may return None for an allow_failure=True call"
  (src/charlie_work/github_capabilities/issues.py:207-215).
- **Copied page loops.** Reconcile's complete PR listing spells a REST route inside an argv
  and runs its own `while True` page loop (src/charlie_work/reconcile.py:383-392). The issue
  listing repeats the loop, and so does aggregate heal's open-PR read
  (aggregate_job_heal.py:233-252). That last one raises its own "not a list" error and imports
  the normalizer sideways from reconcile.
- **Error-phrase matching.** doctor's field-list check sends a data-driven argv
  (`gh.run(cmd, json_output=True)`, doctor.py:1242). It decides "field error or probe
  failure" by matching six phrases in exception text (doctor.py:1249-1258), and first sends
  two list probes just to find a real PR and issue number (doctor.py:1153-1175).
- **Doubles emulate a grammar.** `FakeGitHub.run` is 77 lines of substring and regex matching
  on joined argv, with `hasattr(self, "dependencies_response")` and `runs_response` as scripting
  hooks (tests/_fakes_github.py:448-524). Anything it does not recognise falls through to
  `[]` or `""` (:521-524). A recount by AST finds 35 doubles in 26 test modules (shared fixture
  modules included) that define `run`, and about 11 test sites that assign, setattr or
  mock-configure a replacement on a GitHub client. (The survey's earlier figures of 21 and 42
  were off: most `setattr(..., "run", ...)` hits in tests patch `subprocess.run`.)

Survey census (grep and AST over src): 28 sites call `run` on a GitHub client. 25 are live.
Three are not: `reconcile._fetch_snapshot` (reconcile.py:299, the non-literal caller, which has
no caller in src or tests), `Transport._run_bool`
(src/charlie_work/github_capabilities/transport.py:328, no src caller) and
`LocalFileGitHub._fail` (local_issues.py:578-579). No src caller spells `api graphql`, so the
GraphQL row is dead too.

**Two facts the brief missed, both confirmed by reading:**

1. **ci_fleet depends on `run`.** The installed `ci_fleet.github.GitHubClient` is a deliberately
   one-method protocol, `run(args, *, json_output, allow_failure)`
   (.venv/lib/python3.13/site-packages/ci_fleet/github.py:45-57). charlie-work passes its own
   client into ci_fleet. Examples are workflow.py:2144 (`observe_runner_pool(self.gh, ...)`),
   fleet_dispatch.py:344 (`run_allocation_pass(gh, ...)`) and fleet_dispatch.py:996
   (`provision_runner(gh, ...)`). ci_fleet then calls
   `gh.run(["api", "repos/{owner}/{repo}/actions/runners"], json_output=True)` and similar GETs
   (ci_fleet/runners.py:1343). If `run` is deleted outright, the runner allocation pass starts
   raising `AttributeError`. No charlie-work test drives ci_fleet with a real client, so the
   suite would stay green.
2. **A probable existing defect.** ci_fleet also mints tokens through the same client with
   `["api", "-X", "POST", ".../actions/runners/remove-token"]` (ci_fleet/runners.py:528). The
   table fails closed on any flag and returns no row, and `run_legacy` raises `unsupported argv`.
   tests/test_charlie_work_github_writes.py:149 pins that refusal as intended. So provisioning
   and scale-down through a charlie-work client cannot mint a token today. This is confirmed by
   reading the table, the shim and the pin. It is not confirmed by a failing test or a live run,
   and ci_fleet may catch the error or the path may be off in config. Section 12 asks whether
   this is intended.

Also found by reading: the class-level patches `monkeypatch.setattr(GitHub, "run", ...)` at
tests/test_githublike_protocol_l06.py:248 and tests/test_githublike_protocol_l07.py:127 sit
under methods that no longer call `run`. They intercept nothing, and those tests pass for an
unrelated reason. Neither file was executed to confirm this.

## 3. What already exists

- **ADR-0006** puts typed operations in the capability collaborators above the transport and
  says the argv table only shrinks. This design carries that out. It does not reopen it.
- **Capability machinery.** `github_delegation._COLLABORATORS` installs forwarding delegates
  for every collaborator member and refuses duplicate member names across collaborators
  (src/charlie_work/github_delegation.py:92-104). A new capability is one class plus one
  registration.
- **Reads that already do the hard part.** `RunListRead` resolves a workflow by name, file or
  id. It sends `exclude_pull_requests=true` and pages above 100
  (src/charlie_work/github_transport/json_read.py:250-313). Its column map includes `headSha`
  (json_read.py:229-243). `field_list_probes` covers every registered list with `first:1` and
  `number:0` probes, so no real item number is needed (github_capabilities/_field_probes.py:50-56).
  `probe_verdict` tells a rejected field from an unavailable GitHub
  (_field_probes.py:117-122). `paginate_rest` follows Link headers but caps at
  `MAX_PAGES = 50` (github_transport/pagination.py:28).
- **Exemplars to copy.** github_transport/guarded.py (one `send` hides dry-run, breaker,
  deadline, retry, fallback, budget). github_transport/request.py (frozen requests whose
  mutation-ness is derived, so dry-run cannot be forgotten). merge_path/ (gather, pure decide,
  apply). host/ (a port with Real and Fake). The scripted transport fakes in
  tests/_fake_transport.py (`make_github`) are how newer client tests already work.
- **Prior partial steps.** The table is already fail-closed and ratcheted. The Track 2 umbrella
  (#1582) moved most members onto capabilities. LocalFileGitHub's budget was bumped for #2540
  and #3116 when protocols grew. It is now at 55 on a ceiling of 55
  (.attachment-budgets/entries/src/charlie_work/local_issues.py/class--LocalFileGitHub.json).
- **Constraints already in code.** The dependency cache from #870 must not cache a transient
  failure (issues.py:155-165). The #1713 head-branch fallback must fail closed
  (worktree_pr_lookup.py:41-55). The #2487 closed-issue lane must stay inactive on a local
  backend and on an unscripted fake (worktree_closed_reclaim.py:66-88;
  tests/_worktree_fixtures.py:490-497).

## 4. Goals and non-goals

**Goals**

- No business-logic caller spells gh argv. Each operation has a name, a typed signature, and
  exactly one declared error convention.
- `run` leaves `GitHubLike`, `GitHub`, `LocalFileGitHub` and every test double.
  legacy_argv.py, legacy_run.py and the argv emulation in tests/_fakes_github.py are deleted.
- The only argv-speaking object left is the client handed to ci_fleet. It is off
  `GitHubLike`, accepts exactly one shape, and no business-logic fake emulates it.
- New operations ship with scripted-answer support on the shared fake, so this work adds no
  FakeGitHub subclasses.
- Every step leaves the tree green, and every behaviour change is a named step.

**Non-goals**

- A smaller `GitHubLike`. It trades one untyped member for 14 named ones.
- Retiring the gh-shaped `GitHubRunResult` rendering in github_capabilities/_outcome.py
  (`to_run_result`, `expect_ok`, `expect_json`, codes 124 and 125). About 36 non-legacy
  capability call sites use it. This is the one place the design narrows the agreed end state;
  section 12 asks the operator to accept that.
- Typed PR, issue or workflow-run values. Rows stay REST or gh-dialect dicts. That is the
  separate PR-value candidate.
- Moving `Transport.validate_field_lists`, which runs at startup and has its own stamp tests.
- Converting the roughly 300 FakeGitHub subclasses that override members other than `run`.

## 5. Designs considered

**Minimal (chosen as the base).** Ten named members across three small capabilities
(WorkflowRuns, Snapshots, Diagnostics), plus `Comments.pr_discussion` and `fleet_client()`.
Folds keep the count down. What it does best: it was the only design whose end state is true,
because it found the ci_fleet `run(argv)` contract. Its Snapshots and Diagnostics also pass the
deletion test, since deleting them puts the page loop and the phrase matching back into three
callers and doctor. Its three member-saving folds did not survive review, so they are undone
here:

- Reusing `issue_view` for the closed-issue check would switch the destructive #2487 lane on
  for local-issue repos.
- Reusing `pr_snapshot(head=)` gives the fake one member with two incompatible defaults.
- Folding the blocked-by lookup into `issue_dependencies` loses the "do not cache a failure"
  signal and recurses through the fake (tests/_fakes_github.py:442-446).

**Migration.** Fifteen members, including a `LiveReads` capability grouped by "uncached", with
the safest step mechanics. A replay path in the fake lets converted callers still reach
unconverted `run` overrides. A conventions table drives one contract test across all three
implementations, and an AST call-site ratchet tracks real progress. Not chosen because its
interface is shallow: `rest_pull_rows` and `queued_workflow_runs` are renamed GETs that leave
normalization at callers. It also deletes `run` with no ci_fleet edge. Its replay path,
conventions table, call-site ratchet, narrow worktree reads and dedicated blocked-by member are
grafted in.

**House.** Fourteen members built as builder, shell and reader triples, with one new
`value | GitHubFailure` convention and typed result values. It has the best pure test surface.
Not chosen for four reasons:

- Its new convention fails open on stale doubles, because anything not a `GitHubFailure`
  reads as success.
- It adds a convention the other 45 members do not share.
- It moves `validate_field_lists` without need.
- It has the same ci_fleet break.

Its caller-side pure decisions are grafted in where the logic is real: `plan_superseded_cancels`
and `native_blockers`. So are its builder-equality tests, its rule that every new src module
lands with an importer, and its split of the main_ci_reclaim wire change into its own PR.

## 6. Recommended design

### Module placement

| Module | Contents |
|---|---|
| src/charlie_work/github_capabilities/workflow_runs.py | `WorkflowRunsLike`, `WorkflowRuns` |
| src/charlie_work/github_capabilities/lookups.py | `LookupsLike`, `Lookups` |
| src/charlie_work/github_capabilities/listings.py | `ListingsLike`, `Listings`, the two Reconcile normalizers |
| src/charlie_work/github_capabilities/diagnostics.py | `DiagnosticsLike`, `Diagnostics`, `FieldListCheck` |
| src/charlie_work/github_capabilities/comments.py | gains `pr_discussion` |
| src/charlie_work/ci_fleet_client.py | `CiFleetClient` (package root: a foreign contract, not a capability) |
| src/charlie_work/local_no_remote.py | `no_remote_result`, `refuse_no_remote`, one null mixin per new sub-protocol |
| src/charlie_work/workflow_run_plans.py | pure `plan_superseded_cancels` (package root, never under orchestration/) |
| tests/_fakes_github_ops.py | `OpScript`, `NamedOpsFake` (tests/_fakes_github.py is at 779 of 800 lines) |
| tests/_github_op_conventions.py | one row per named operation |

New classes instead of growing existing ones, because of the attachment budgets (survey AST
counts): Issues is at 9 on a ceiling of 9, Transport is at 16 over a ceiling of 12, PullRequests
is at 10 with no entry, and Checks, Labels and MergeBranch are at 8 against the 8.5 fence.
WorkflowRuns ends at 5, Lookups at 4, Listings at 2 and Diagnostics at 2. Comments goes from 4 to
5. The import direction stays github, then github_capabilities, then github_transport.

### Caller-visible interface

Each operation keeps the convention its call sites use today, declared in the docstring and in
tests/_github_op_conventions.py. There are three conventions:

- **value**: returns a `GitHubRunResult` and never returns failure any other way.
- **none**: returns `None` when the read failed.
- **rows**: returns every row or raises `GitHubError`, so `[]` always means GitHub has zero.

"Never raises" excludes `PassDeadlineExceeded`. It is a `BaseException` that the guard raises
on any send (src/charlie_work/pass_deadline.py:65-72), and it must keep propagating.

```python
# github_capabilities/workflow_runs.py
RunCommand = Literal["rerun", "rerun_failed", "cancel"]

@runtime_checkable
class WorkflowRunsLike(Protocol):
    def workflow_run_command(self, run_id: int, command: RunCommand) -> GitHubRunResult:
        """value. POST actions/runs/{id}/rerun | rerun-failed-jobs | cancel.
        Dry-run: the guard sends nothing and the result is ok=True."""
    def workflow_runs_on_branch(
        self, workflow: str, branch: str, *, status: str | None = None,
        event: str | None = None, limit: int = 100,
    ) -> GitHubRunResult:
        """value. .value: list of gh-dialect rows (databaseId, status, createdAt,
        headBranch, headSha), newest first, via RunListRead."""
    def workflow_run(self, run_id: int) -> dict[str, Any] | None:
        """none. One REST run object, read fresh."""
    def actions_job_log(self, job_id: int) -> str | None:
        """none. Plain-text job log (follows the redirect to the signed URL)."""

class WorkflowRuns(CapabilityCollaborator):
    # the four above, plus one member deliberately not on the protocol:
    def self_hosted_runners(self) -> dict[str, Any]:
        """rows-style: raises GitHubError. Concrete GitHub only (fleet_registry)."""

# github_capabilities/lookups.py  (one narrow fact about one object; never cached here)
@runtime_checkable
class LookupsLike(Protocol):
    def issue_blocked_by(self, issue_number: int) -> GitHubRunResult:
        """value. .value: the REST dependencies/blocked_by list."""
    def pr_numbers_for_head(self, branch: str) -> GitHubRunResult:
        """value. .value: [{"number": n}, ...] in any state for this head branch."""
    def pr_merge_state(self, pr_number: int) -> GitHubRunResult:
        """value. .value: {state, mergedAt, headRefOid}."""
    def issue_state(self, issue_number: int) -> GitHubRunResult:
        """value. .value: {"state": "OPEN" | "CLOSED"} and nothing else."""

# github_capabilities/listings.py  (complete listings Reconcile acts on)
@runtime_checkable
class ListingsLike(Protocol):
    def all_pull_requests(
        self, *, state: Literal["all", "open"] = "all", max_pages: int | None = None
    ) -> list[dict[str, Any]]:
        """rows. Paged page=1..N until a short page, normalized to the
        RECONCILE_PR_FIELDS shape. A non-list page raises."""
    def all_issues(self) -> list[dict[str, Any]]:
        """rows. Every issue in every state, PR-shaped rows dropped, normalized."""

# github_capabilities/comments.py  (one member added)
DiscussionSurface = Literal["issue_comments", "reviews", "review_comments"]
class CommentsLike(Protocol):
    def pr_discussion(
        self, pr_number: int, surface: DiscussionSurface = "issue_comments"
    ) -> list[dict[str, Any]] | None:
        """none. Every item on one surface, oldest first, all pages."""

# github_capabilities/diagnostics.py
@dataclass(frozen=True)
class FieldListCheck:
    constant: str
    field_count: int
    rejected: tuple[str, ...] = ()
    unavailable: str = ""

@runtime_checkable
class DiagnosticsLike(Protocol):
    def auth_status(self) -> GitHubRunResult:
        """value. The gh-local auth check, a CliRequest through the guard."""
    def field_list_report(self) -> tuple[FieldListCheck, ...]:
        """Never raises. One check per registered constant; no stamp read or write."""

# github.py
@runtime_checkable
class GitHubLike(CommentsLike, LabelsLike, ChecksLike, RepoMetaLike, PullRequestsLike,
                 IssuesLike, MergeBranchLike, WorkflowRunsLike, LookupsLike,
                 ListingsLike, DiagnosticsLike, Protocol):
    @property
    def dry_run(self) -> bool: ...
    def fleet_client(self) -> "ci_fleet.github.GitHubClient":
        """The client to hand to ci_fleet, and nowhere else."""
    # run is gone

# ci_fleet_client.py
@dataclass(frozen=True)
class CiFleetClient:
    """ci_fleet.github.GitHubClient over the guard. Accepts exactly ["api", PATH]
    (a REST GET, query string allowed, no flags) and raises GitHubError for any
    other argv, so the two token-mint POSTs stay refused as today."""
    def run(self, args: list[str], *, json_output: bool = False,
            allow_failure: bool = False) -> Any: ...

# workflow_run_plans.py (pure)
@dataclass(frozen=True)
class SupersededPlan:
    total_queued: int
    keep: dict[str, Any] | None
    cancel: tuple[dict[str, Any], ...]
def plan_superseded_cancels(rows: Sequence[dict[str, Any]]) -> SupersededPlan: ...

# worktree_pr_lookup.py: the narrow consumer port keeps its name, loses run
class WorktreeCleanGH(Protocol):
    def pr_numbers_for_head(self, branch: str) -> GitHubRunResult: ...
    def pr_merge_state(self, pr_number: int) -> GitHubRunResult: ...
    def issue_state(self, issue_number: int) -> GitHubRunResult: ...
```

Test side:

```python
# tests/_fakes_github_ops.py
class OpScript:
    def answer(self, op: str, *answers: Any) -> None: ...  # FIFO, last repeats; Exception raised
    def calls_to(self, op: str) -> list[tuple[tuple[Any, ...], dict[str, Any]]]: ...
class NamedOpsFake:
    @property
    def ops(self) -> OpScript: ...  # created lazily: 190 subclasses skip super().__init__
def op_ok(value: Any = "") -> GitHubRunResult: ...
def op_failed(error: str) -> GitHubRunResult: ...
```

### What is hidden

- The gh command grammar.
- The four-plus-one return shapes.
- REST routes and paging rules, including the uncapped page loop for Listings.
- The REST-to-gh row normalizers, which move out of reconcile.py.
- Workflow resolution.
- That dry-run suppression comes from `Request.is_mutation`.
- Field-list probe mechanics and the error-phrase table.
- That LocalFileGitHub has no remote.
- For tests, argv regexes and the `hasattr` hooks.

### Call sites before and after

aggregate_job_heal.py:255-264, before: the three-way ladder described in section 2. After:

```python
def _rerun_failed_jobs(gh: GitHubLike, run_id: int) -> tuple[bool, str | None]:
    result = gh.workflow_run_command(run_id, "rerun_failed")
    if result.ok:  # includes dry-run: the guard answered and sent nothing
        return True, None
    return False, result.error or f"gh run rerun {run_id} exited {result.returncode}"
```

github_capabilities/issues.py:185-215, before: an argv GET, then branches for
`GitHubRunResult`, a bare value and `None`. After: the cache check, the fail-open warning, the
not-cached-on-failure rule, and the function name and signature (patched by name in
tests/test_charlie_work_fleet_status.py) all stay. Only the fetch changes:

```python
result = gh.issue_blocked_by(issue_number)
if not result.ok:
    logger.warning("GitHub dependencies API failed for issue #%d: %s - treating as "
                   "no dependencies", issue_number, result.error)
    return []          # not cached, as today
value = result.value   # classification of value below is unchanged
```

workflow.py:2144, before: `observe_runner_pool(self.gh, ...)`. After:
`observe_runner_pool(self.gh.fleet_client(), ...)`. The same change applies at every hand-off
site, including the guard wrapper `run_allocation_pass_with_ci_fleet_guard` (defined at fleet_dispatch.py:289, called at fleet_dispatch.py:726 and runners_provision_allocate_command.py:289), which is converted itself rather than only its inner call at fleet_dispatch.py:344.

## 7. Dependency strategy

- **GitHub (true external).** Reached only through the existing guarded transport. No new
  port. The new capabilities build `RestRequest`, `CliRequest` or `RunListRead` and use the
  existing `_send` helpers. Retry, breaker, deadline, dry-run, fallback, token and budget stay
  where ADR-0006 put them. The `GitHubLike` seam keeps its three implementations: GitHub,
  LocalFileGitHub, and the FakeGitHub family through `NamedOpsFake`.
- **ci_fleet (external package).** A foreign port with a one-method protocol owned by
  ci_fleet. The real side is `CiFleetClient`. The no-remote side is a client in
  local_no_remote.py that reproduces LocalFileGitHub's current failure. The test side is a
  recording stub that answers `[]` or `""`, as FakeGitHub's fall-through does today
  (tests/_fakes_github.py:521-524). The runner invariants in CLAUDE.md and ADR-0002 hold: this
  client relays reads only.
- **LocalFileGitHub.** Each new member is one line calling `no_remote_result()` (value
  convention), returning `None` (none convention) or `refuse_no_remote(op)` (rows convention).
  The member lives in a null mixin that mirrors exactly one sub-protocol. Two existing answers
  are kept on purpose:
  - Reconcile never calls the listings on a local backend (reconcile.py:1255-1260).
  - The worktree reads fail closed, so the #2487 lane stays inactive.
- **git, processes, clock, filesystem, state.json.** None are new. Owner and repo resolution
  stays behind the guard. No new operation writes state or events. Callers keep recording
  through `_record_event` and `append_event`. The only visible instrumentation change is the
  spend-ledger capability label, which moves from `gh.<noun>_<verb>` (legacy_run.py:56-60) or the route-derived `rest.<family>` to
  collaborator names.

## 8. Testing

**Characterization first (step 1, tests only).** The pins are driven through callers over
`make_github` with scripted transport fakes, plus LocalFileGitHub and a plain FakeGitHub, so
they never mention `gh.run` and survive the migration. They cover:

- The six run-command sites: accepted, refused with GitHub's text reaching the classifier, and
  dry-run counted as triggered or cancelled.
- The run reads, and `main_ci_reclaim`'s exact list request.
- Reconcile paging: short page, empty first page, PR rows dropped, non-list raises.
- The job log (redirect followed), the three discussion surfaces, and the blocked-by cache
  rules (failure not cached, 404 cached).
- The worktree lane: 0, 1 and many matches; "lookup failed: unknown" on a plain fake; the
  issue check is False on LocalFileGitHub.
- The doctor rows.
- Every ci_fleet argv shape, including the two refused token-mint POSTs.
- Today's spend-ledger labels.
- An AST call-site ratchet: 28 today, counted per file, may only shrink. This is the real
  progress pin, because ROW_COUNT lags.

**At the new interface.**

- tests/test_github_workflow_runs.py, test_github_lookups.py, test_github_listings.py and
  test_github_diagnostics.py cover the Request seen, the declared convention, dry-run, and the
  label booked.
- Request builders are compared by equality to frozen Requests, and every mutation has
  `is_mutation` True.
- tests/test_github_op_contract.py is parametrized over `OP_CONVENTIONS`. For each operation it
  drives a failure through GitHub, LocalFileGitHub and the fake, and asserts the one convention
  holds. It excludes `PassDeadlineExceeded`.
- A conformance test derives the member list from the four sub-protocols and checks that
  `NamedOpsFake` matches parameter names.
- Table tests for `plan_superseded_cancels`.
- tests/test_ci_fleet_client.py covers the one accepted shape and every refusal. The mutating
  spellings from tests/test_charlie_work_github_writes.py:145-152 move here.
- A seam test in tests/test_ci_fleet_seams.py checks that every client passed to a
  `ci_fleet.charlie_work_adapter` function is a `fleet_client()` result.

New tests go in new files. tests/test_githublike_protocol.py (42 of 42) and
tests/test_local_issues.py (37 of 37) are at their test-module budgets.

**The fake during transition.** Each named method on `NamedOpsFake` resolves in this order:

1. A scripted answer.
2. If the double's class overrides `run`, replay the legacy argv through it and normalize the
   shape, so every unconverted override keeps intercepting.
3. The data default: `runs_response`, `job_logs`, the `pr_external_*` maps, `prs`, `issues`
   for Listings. For the three worktree reads the default is `op_failed("unknown")`, which is
   today's fall-through text exactly.

The replay is deleted in the step that removes `FakeGitHub.run`.

**Rewritten or retired, and what happens to patch sites.**

- tests/_fakes_github_rerun.py: `FakeGitHubWithRerunCapture` overrides `workflow_run_command`
  and keeps appending the legacy list form to `rerun_calls`. About 90 assertions stay
  untouched.
- tests/_reconcile_fixtures.py, tests/_worktree_fixtures.py, tests/_doctor_fixtures.py and
  tests/test_main_ci_reclaim.py: the root doubles gain the mixin or named methods in their
  family's step. `_worktree_fixtures._FakeGH` keeps writing its `.calls` list.
- Patches on `get_github_issue_dependencies` (tests/test_charlie_work_fleet_status.py at 96,
  169, 265 and 338; tests/test_fix_event_dedup.py:599) keep intercepting, because name and
  signature survive. No test patches `_gh_api_list`, `_actions_job_log_text`, `_fetch_prs`,
  `_fetch_issues` or `cancel_superseded_runs` (survey grep), so those names can change freely.
  The wrapper names are kept anyway.
- Class-level `run` patches: l06:248 and l07:127 are vacuous and get rewritten on
  `make_github`. l07:253 is rewritten in the blocked-by step. The setattr test at l09:273 probes through
  `gh._run_bool`, so it is deleted with `_run_bool` in step 2. The
  `autospec(monkeypatch, GitHub, "run", ...)` at tests/test_charlie_work_fleet_status.py:259
  is rewritten in step 14.
- Lexical-def pins: tests/test_githublike_protocol_l06.py:513 and l09:66 and :136 pin GitHub's
  defs to `{"__post_init__", "run"}`. They become `{"__post_init__", "run", "fleet_client"}` in
  step 7 and `{"__post_init__", "fleet_client"}` in step 15.
- Tests that use `gh.run(["api", ...])` only as a vehicle into the guard (tests/test_github_run.py,
  test_github_circuit_breaker.py, test_http_transport.py and six others, about 65 sites): they
  are repointed at a helper in tests/_fake_transport.py built on `_send`, and keep pinning the
  same rendering.
- tests/test_github_transport_legacy_argv.py loses rows step by step and is deleted with the
  table.

## 9. Migration plan

1. **Pin current behaviour.** Files: tests/test_gh_argv_edge_characterization.py,
   tests/test_gh_argv_call_site_ratchet.py. Behaviour change: none. Gates: collect-only;
   parametrize to stay under the test-module fence. Split runs, reads and doctor into separate
   issues if one is too large for a Worker.
2. **Delete the argv surface nothing calls.** Removes the GraphQL row, `reconcile._fetch_snapshot`
   and `Transport._run_bool`, with its two tests and its `TRANSPORT_MOVED_MEMBERS` entry at
   l09:45-57. `test_run_stays_lexical_not_a_delegate` is kept. ROW_COUNT goes from 5 to 4.
   The 12 GraphQL-through-argv test sites are repointed at `GraphQLRequest`. Files:
   legacy_argv.py, reconcile.py, github_capabilities/transport.py and the four test files.
   Behaviour change: `run(["api", "graphql", ...])` now raises `unsupported argv`; only tests
   did this. Gates: reconcile.py shrinks under its ratchet, and Transport loses a member.
3. **Scaffolding.** Adds tests/_fakes_github_ops.py, tests/_github_op_conventions.py and
   tests/test_github_op_contract.py (empty table). FakeGitHub inherits `NamedOpsFake`, which adds
   two lines. Adds src/charlie_work/local_no_remote.py, and `LocalFileGitHub._fail` callers use
   `no_remote_result()`. Behaviour change: none. Gates: the new src module has an importer
   (local_issues.py), which satisfies the dormant-island rule. LocalFileGitHub goes from 55 to 54.
4. **WorkflowRuns: the run command.** Adds the collaborator, registration and union. Converts
   aggregate_job_heal.py:257, pr_body_closing_autofix.py:235, workflow.py:2926,
   orchestration/misc_checks.py:466, github.py:710 and main_ci_reclaim.py:433, deleting their
   ladders. Deletes `_run_row` and the rerun and cancel branch of FakeGitHub.run. Behaviour
   change: the dry-run string is replaced by an ok result, and every caller already counted
   both as success. The spend label `gh.run_rerun` / `gh.run_cancel` becomes `workflow_runs`.
   Gates: workflow.py (4 lines of headroom) and misc_checks.py (9 lines) must be net negative,
   which removing the ladder gives. misc_checks.py is an in-method edit under orchestration/,
   declared as a rewrite (the AST-equivalence gate is advisory). ROW_COUNT does not change.
5. **WorkflowRuns reads.** Adds `workflow_runs_on_branch`, `workflow_run`, `actions_job_log`
   and `self_hosted_runners`, plus `plan_superseded_cancels`. Converts github.py:655
   (`cancel_superseded_runs` keeps its name and its error text), main_ci_reclaim.py:417 (the
   re-read before cancel stays in the shell), workflow.py:1680 and fleet_registry.py:669. Gives
   the MagicMock doubles in tests/test_fleet_registry.py explicit return values. Deletes
   `_run_list_row`; ROW_COUNT goes to 3. Behaviour change: spend labels only.
6. **main_ci_reclaim list request.** main_ci_reclaim.py:351 moves to
   `workflow_runs_on_branch(file, default_branch, event="push", limit=max_runs_scanned)` and
   reads gh-dialect keys. Behaviour change: the request gains `exclude_pull_requests=true` and
   pages above 100 instead of sending an over-limit `per_page`. This is its own PR, with a live
   payload for the Janitor gate's external-API evidence.
7. **ci_fleet edge client.** Adds ci_fleet_client.py, `fleet_client` on GitHubLike, GitHub,
   the no-remote client and the fake. Converts every hand-off site, starting with an AST census:
   workflow.py:2144; fleet_dispatch.py:344, :726 (the guard wrapper), :954, :996 and :1027;
   runners_pool_command.py:109, :209, :268, :316, :381 and :431;
   runners_provision_allocate_command.py:113, :194 and :289 (the second caller of the guard wrapper). Adds the seam test and edits the
   lexical-def pins. Behaviour change: none (same GETs, same refusals). Gates: ADR-0002 is
   respected, since no allocation logic moves. fleet_dispatch.py has 174 lines of headroom.
   LocalFileGitHub goes back to 55.
8. **Lookups: blocked-by.** Adds `Lookups` and `issue_blocked_by`, and converts issues.py:185.
   `Issues._foreign_blocker_is_open` (issues.py:441) sends a typed `RestRequest` with no new
   member. Doubles that matched "dependencies" become answers. `FakeGitHub.issue_dependencies`
   keeps calling the wrapper (no recursion, because the wrapper now calls `issue_blocked_by`).
   The LocalFileGitHub cache-miss test keeps "one warning, one call". Rewrites l07:253.
   Behaviour change: none in production. A fake that answered `None` now reaches the "API
   failed" warning, and both paths return `[]`. Gates: Issues stays at 9.
9. **Lookups: worktree reads, fail closed on an unresolvable repository.** Adds the three
   reads and retypes `WorktreeCleanGH`. Converts worktree_pr_lanes.py:100,
   worktree_pr_lookup.py:53 and worktree_closed_reclaim.py:75, deleting
   `WORKTREE_PR_HEAD_FIELDS` and `WORKTREE_ISSUE_STATE_FIELDS` and updating
   tests/_field_list_lint.py. Behaviour change, named: when the repository slug cannot be
   resolved, the PR view and head lookup return ok=False and decline per worktree, instead of
   raising out of `clean_worktrees`. The issue check keeps the narrow `state` field and stays
   inactive on local backends. The head lookup stays on the gh-dialect GraphQL read, so fork
   PRs still count as matches.
10. **Listings.** Adds `all_pull_requests` and `all_issues` as a manual page loop, never
    `paginate_rest`. Moves the two normalizers verbatim into listings.py and re-exports them
    from reconcile.py (tests import them there at tests/test_reconcile.py:41-42 and via heal).
    Converts reconcile.py:389 and :454 and aggregate_job_heal.py:237, which keeps
    `max_pages=10`. Rewrites tests/_reconcile_fixtures.py and the `gh.run_calls` assertions (the presence checks at tests/test_reconcile_drift_state.py:50-51 and the absence checks at tests/test_reconcile.py:618-619 and :659-660, which would pass vacuously after the move). Behaviour change: none on the wire. Error wording still contains
    "refusing to treat an unreadable". Spend labels `rest.pulls` and `rest.issues` become
    `listings`. Gates: verbatim move for the AST-equivalence gate; reconcile.py shrinks.
11. **Comments.pr_discussion.** Converts workflow.py:1842, orchestration/helpers_packet.py:49
    and merge_path/gather.py:523 (failure stays `None` there), and deletes `_gh_api_list`.
    Behaviour change: spend labels only. Gates: Comments goes to 5. LocalFileGitHub goes to 56,
    which needs one acknowledged bump that step 15 returns. helpers_packet.py gets an in-place
    edit with no new top-level def.
12. **Diagnostics: auth_status.** Adds the capability and converts doctor.py:1531. Deletes the
    CLI row; ROW_COUNT goes to 2. Behaviour change: none (same row text).
13. **Diagnostics: field_list_report.** Rewrites `_validate_gh_field_lists`
    (doctor.py:1145-1273) as a loop over checks and deletes the two find-a-number probes and
    `PROBE_NUMBER_FIELDS`. Deletes `_json_row`; ROW_COUNT goes to 1. Behaviour change, named:
    doctor --live shows ten rows instead of eight, the "skipped (no PR/issue available)" rows
    disappear, and a rejection lists field names instead of raw error text. Gates: doctor.py
    shrinks by about 100 lines. Transport gains nothing.
14. **Retarget run-as-vehicle tests.** Test-only work: the guard suites, the vacuous patches,
    tests/test_charlie_work_fleet_status.py:259, and the `request_for_argv` tables.
    Behaviour change: none. Gates: collect-only after each file. May split into two issues.
15. **Delete the edge.** Removes `run` from GitHubLike, GitHub, LocalFileGitHub, FakeGitHub and
    the remaining doubles, along with the replay path. Deletes legacy_argv.py, legacy_run.py and
    their test. The call-site ratchet becomes a zero assertion. Updates the docstrings that call
    `run` the interception seam. Adds an addendum to ADR-0006 and a superseding note to the
    Track 2 design doc's section 3.3. Behaviour change: an out-of-tree caller of `GitHub.run`
    gets `AttributeError`; the ci_fleet path is already on `fleet_client()`. Gates:
    LocalFileGitHub goes back to 55; lower its entry.

## 10. Invariants and decision records touched

- **CLAUDE.md invariants.** `FieldListCheck` and `SupersededPlan` are frozen dataclasses. No
  JSON write is added. Labels and state.json are untouched, and no label string appears. Events
  keep the dual write, and only the capability label in spend rows changes. Runner allocation
  stays in ci_fleet, and the edge client relays reads only. `EXIT_RESTART_REQUESTED` is not
  involved. No Adapter is touched. External-process errors stay values: `auth_status` is a
  value, and `PassDeadlineExceeded` still propagates by design.
- **ADR-0006 is followed.** Its rule that FakeGitHub at the GitHubLike seam is unchanged (which legacy_argv.py's docstring cites as the reason run stays) ends
  here, and that needs an addendum. **ADR-0002** is respected. No ADR is contradicted.
- **CONTEXT.md.** Candidate entries, for the operator to decide: **Workflow run** (a GitHub
  Actions run, distinct from a Repo pass or a Worker), **Listing** (a complete paged read that
  Reconcile acts on; chosen over "snapshot", which CONTEXT.md already uses for the Review packet)
  and **Edge client** (the argv client handed to ci_fleet; "Adapter" is reserved for worker
  launch, and "Host port" does not fit because ci_fleet is not the host).

## 11. Risks, and the strongest argument for leaving this alone

- **ci_fleet hand-offs.** A missed site sends a client without `run` into the unattended
  allocation path, and the repo has no pyright or mypy gate. Mitigations: the step 7 census,
  the seam test, and step 7 landing before step 15.
- **Silent non-interception.** A `run` override that injected a failure stops being called
  once its site converts. The replay path covers this until step 15, and each family step
  lists its overrides. MagicMock doubles become truthy `.ok`, so each step gives them explicit
  answers.
- **Root doubles.** About 29 root doubles share no base with FakeGitHub. They fail loudly with
  `AttributeError`, but only on exercised paths, so each Worker runs the full suite.
- **Tight budgets.** Tight budgets everywhere: LocalFileGitHub at its ceiling,
  workflow.py at 5396 of 5400, misc_checks.py at 791 of 800, tests/_fakes_github.py at 779 of
  800. Step 11 needs one bump.
- **Uncapped page loop.** If a Worker implements Listings with `paginate_rest`, a repo past
  5,000 items fails every Reconcile pass.
- **Shared hot files.** Steps 3 to 13 all edit github.py's union, github_delegation.py,
  local_no_remote.py and the fake. Their issues should declare `Blocked by` edges so the
  Dependency gate runs them in order.
- **Spend-ledger labels change in most steps.** No src consumer keys on them (survey grep).

**The strongest argument for leaving this alone** (the skeptic's, unsoftened): `run()` is one
uniform way to issue a one-off REST GET without touching the protocol, LocalFileGitHub,
FakeGitHub and the attachment budgets. The table is already closed, fails closed on mutations,
and is ratcheted downward, so the hazard is bounded today. Replacing it means about a dozen
new protocol members, each mirrored in LocalFileGitHub, FakeGitHub and whichever of the 29
root doubles exercise that path, for call sites that mostly have exactly one caller each.
Several of those callers live in over-cap files (workflow.py, reconcile.py) and under
orchestration/, where the AST-equivalence gate complicates edits. A careful maintainer could
let the row-count ratchet do the work opportunistically. This design adds a further cost of its
own: the argv grammar never reaches zero while ci_fleet's protocol is `run(argv)`.

## 12. Open questions for the operator

1. **ci_fleet contract.** (a) Keep the one-row edge client as designed, (b) keep a narrowed
   `run` on the concrete GitHub only, or (c) change `ci_fleet.github.GitHubClient` in the
   ci_fleet repo first. This crosses ADR-0002.
2. **Token-mint POSTs.** They are refused through a charlie-work client today. Is that intended
   (ci_fleet provisions with its own client), or a defect to file separately? The edge client
   pins whichever you choose.
3. **Amended end state.** Do you accept that _outcome.py's rendering stays, and that retiring
   the gh-shaped `GitHubRunResult` becomes a separate candidate?
4. **Error conventions.** Keep each site's current convention (this design), or introduce a
   uniform failure value type? The latter needs a CONTEXT.md term and an ADR.
5. **ADR-0006.** Is an addendum enough to end the "run stays" statement and the Track 2
   patch-seam rule, or do you want a new ADR?
6. **Named behaviour changes.** Approve each one: step 6 (reclaim request), step 9 (decline
   instead of raise on an unresolvable repository) and step 13 (doctor rows). Do any runbooks
   quote the old doctor wording?
7. **LocalFileGitHub budget.** Null mixins per sub-protocol (this design, one bump), or
   in-class one-liners with a bump to about 69?
8. **Vocabulary.** Should Workflow run, Listing and Edge client be added to CONTEXT.md?
9. **Sequencing against the FakeGitHub scripting candidate.** Ship `OpScript` here, scoped to
   the new operations, or land it first as its own issue?
10. **Janitor gate.** Its `.run(["api", ...])` arm (janitor.py:108) matches nothing after step
    15. Delete it, or repoint it at Request construction?
11. **Commitment.** Schedule all 15 steps, or only the first tranche (steps 1 to 7) and let the
    call-site ratchet carry the rest?
