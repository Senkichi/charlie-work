# Runbook

Operational procedures for running `charlie` day to day. For the
architecture behind these procedures, see [ARCHITECTURE.md](ARCHITECTURE.md).
For exact command sequences per worker adapter, see
[WORKFLOWS.md](WORKFLOWS.md).

## Reading status and `state.json`

```powershell
uv run charlie roll-call --json
```

`OrchestratorApp.status()` returns: `ready_issue_count` (open issues labeled
`automated-ready`), `available_issue_count` (of those, how many are
actually dispatchable — no active or terminal label already present),
`active_issue_count`, `open_linked_pr_count`, `auto_merge_enabled`, the full
`issues`/`prs` lists (each issue annotated with `dispatchable: bool`), and
`last_generated_at` (from `state.json`'s `generated_at` field).

**`state.json` is a derived cache, not the source of truth** — GitHub labels
are (see [ARCHITECTURE.md](ARCHITECTURE.md#hub-and-spoke-model)). If you
suspect `state.json` has drifted from reality, trust `gh issue list --label
agent:in-progress` / `gh pr list` over what's on disk; `roll-call` itself
already re-queries GitHub live, it does not read state for its counts.

Raw inspection:

```powershell
Get-Content .var\charlie-work\state.json | ConvertFrom-Json | Select-Object -ExpandProperty events | Select-Object -Last 20
```

The `events` array is a bounded recent-activity view, **not** the audit trail —
`state.append_event` caps it at `state.DEFAULT_EVENT_RING_SIZE` (2000) entries,
overridable via the `runtime.event_ring_size` config knob. Every `intake`,
`dispatch`, `review_packet`, `record_review`, `merge_ready`, and `spec_review`
call appends one entry with a UTC timestamp and a payload.

The audit trail is `events.db`, the unlimited append-only SQLite database
written alongside `state.json` — every event is dual-written to it, so anything
evicted from the ring is still there. Reach for it, not the ring, whenever the
question is about history rather than the last few minutes:

```powershell
.venv\Scripts\python.exe -c "from pathlib import Path; from charlie_work.instrumentation import event_counts_by_kind; print(event_counts_by_kind(Path('.var/charlie-work/state.json')))"
```

Note the argument is the **`state.json`** path, not `events.db` — every one of
these helpers takes `state_path: Path` and derives the database beside it
(`instrumentation.py:334`). Passing a string fails; passing the `.db` path only
works by coincidence of that derivation.

`query_events()` filters by `kind`, `ts`, `correlation_id`, `pr_number`, and
`issue_number` (all indexed); `events_by_correlation_id()` returns every event
from a single `loop()` pass.

Scale of the difference, measured on this fleet: 22,467 events in `events.db`
against a 2000-entry ring. If you reason about anything older than the last few
hours from the ring alone, you are reading roughly the most recent 9% of history.

For the reviewer-effort A/B experiment specifically, `charlie
experiment-report --experiment review_effort` is the read-only per-PR
read-out over `events.db` — see
[review-effort-experiment.md](review-effort-experiment.md) for the metric
definitions and the experiment's stopping rule.

## Label meanings and legal transitions

| Label | Meaning | Set by |
|---|---|---|
| `automated-ready` | Operator-applied. Issue is eligible for automation. | Human, on GitHub. |
| `agent:queued` | Manual adapter dispatch wrote a session manifest; no worker independently confirmed yet. | `work` → event `queued`. |
| `agent:in-progress` | A non-manual adapter actually launched a worker. | `work` → event `dispatched`. |
| `agent:pr-open` | A PR exists and `review()` has run against it at least once. | `why-charlie-hate` → event `review_started`. |
| `agent:reviewing` | Set alongside `agent:pr-open` in the same transition; distinguished for readability, not a separate state. | `why-charlie-hate` → event `review_started`. |
| `agent:needs-rework` | `verdict --decision request_changes`, under the rework cap. | `verdict` → event `rework_requested`. |
| `agent:done` | PR merged via `ship-it`. Every `active` label is removed in the same transition. | `ship-it` → event `merged`. |
| `agent:human-needed` | `verdict --decision blocked` (a product/security decision is needed) or the rework cap exhausted. Terminal — no further automation happens until a human clears it. | `verdict` → event `escalated`/`blocked`. |
| `agent:operator-queue` | Mechanical escalations (`reason_class == "mechanical"`) land here instead of `agent:human-needed`, so human attention is reserved for judgment calls. Terminal. | `operator_queued` / `redispatch_operator_queued` edges and the de-escalation cap-exhaustion path. |
| `agent:prose-only-deps` | Issue has prose-only dependencies that need structured blocker declarations (`Blocked by #N`). Terminal — held out of dispatch. Intake re-checks the body every pass and strips the label again once the trigger no longer trips (issue #1902, event `intake_prose_only_deps_cleared`). | Intake pass (event `intake_prose_only_deps` / `intake_prose_only_deps_cleared`). |
| `agent:merge-hold` | Transient operator signal, not a workflow state: while present on the PR or its issue, `ship-it`/merge-ready refuses to merge. Survives non-terminal transitions; stripped by `merged` and `closed_unmerged`. | Human, on GitHub. |
| `collect-gate-exempt` | PR-only, operator-applied escape hatch for the collect-only gate's fail-closed verdict (legitimate test deletions/renames); the gate reads the PR's live labels. Not a workflow or terminal label. | Human, on the PR (see the collect-only gate section below). |
| `agent:cross-repo-override` | Operator's one-step recovery valve for a cross-repo-gate false positive: when present, both `cross_repo_gate` and `cross_repo_scope_gate` are skipped for that issue. Not a workflow or terminal label. | Human, on the issue. |
| `agent:review-ready` | Local-file issue source only (`local_issues.enabled`): a worker's session ended with commits and there was no remote to push to, so the branch is the deliverable. Terminal, but **not** an escalation — nothing went wrong. | `dead_worker_reap._park_local_work_for_review` → event `local_work_ready`. |

`agent:blocked` is a removed/legacy label (issue #1963): no transition ever
applied it — the `blocked` verdict edge adds `agent:human-needed`. The label
may still exist on repos bootstrapped before its removal; treat any issue
carrying it as `agent:human-needed`.

Legal transitions are exactly `labels.py`'s `_edges()` table — see the
mermaid diagram in
[ARCHITECTURE.md](ARCHITECTURE.md#label-state-machine). Two invariants worth
internalizing operationally:

- `LabelConfig.terminal = {done, human_needed, prose_only_deps,
  operator_queue, review_ready}` and
  `LabelConfig.active = {queued, in_progress, pr_open, reviewing,
  needs_rework}`. `_is_dispatchable()` refuses to dispatch an issue that
  already carries any active *or* terminal label — so **removing a stale
  label by hand is sometimes the correct unblock**, not just adding one.
- `agent:reviewing` is removed by both `rework_requested` and `escalated`,
  never left dangling alongside `agent:needs-rework` or
  `agent:human-needed`.

## Handling `agent:human-needed` escalations

An issue lands on `agent:human-needed` for one of two reasons, both recorded
in `review-decision.json` under `.var/charlie-work/prs/pr-<n>/`:

1. **Explicit block** (`"decision": "blocked"`) — a reviewer decided a
   product or security call is needed before more automation should touch
   this PR. Read `summary` in the decision file for the reviewer's
   reasoning.
2. **Rework cap exhausted** (`"decision": "request_changes", "escalated":
   true`) — the PR has been through `review.max_rework_cycles` (default `2`;
   both shipped example profiles also set `2`) rounds of `request_changes`
   without converging. This usually means the issue brief was wrong,
   ambiguous, or the acceptance criteria are unimplementable as written —
   not that "one more rework round" will fix it.

**Recovery**: fix the underlying problem (rewrite the issue, resolve the
product ambiguity, or manually push a fix to the PR branch yourself), then
either:

- Re-run `charlie verdict --pr <n> --decision approved
  --summary-file <path>` once you've verified it's actually fixed, which
  routes straight to `ship-it` eligibility, or
- Manually swap `agent:human-needed` back to `agent:reviewing` (or
  `agent:needs-rework`) on GitHub and re-run `charlie why-charlie-hate --pr <n>` to
  regenerate a fresh packet before deciding again (add `--force-rereview` if
  the command refuses to discard a still-valid recorded verdict).

There is no automatic un-escalation — a human decision, once escalated,
requires a human (or an explicit re-`verdict`) to move the issue
forward again.

## Handling `agent:review-ready` (local-file issue source)

Only reachable when `local_issues.enabled: true` (see
[README.md#local-file-issue-source](../README.md#local-file-issue-source)).
An issue lands here when a worker's session ended with commits on its branch
and there was no remote to push to — the branch itself is the deliverable,
not a PR. This is a **success** state, not an escalation:
`agent:review-ready` is terminal (it holds the issue out of dispatch, same as
`agent:human-needed`) but deliberately a distinct label, so it never inflates
escalation counts.

The issue file itself carries a comment naming the branch to review (appended
below `<!-- charlie-work:comments -->` by `LocalFileGitHub.issue_comment`).

**Recovery**: review the named branch by hand (`git log`, `git diff` against
your default branch), merge it however you normally would, and close the
issue yourself — nothing in this repo pushes, opens a PR, or merges on your
behalf for a local-file issue. `charlie unescalate` is a no-op here (it only
acts when an issue's recorded status is `escalated`, which a review-ready
issue never has) — clear `agent:review-ready` by hand once you're done.

## Corrupt-state quarantine recovery

`state.load_state()` never raises on a truncated or malformed
`state.json`. On a `JSONDecodeError` or `OSError` reading it, the file is
renamed in place to `state.json.corrupt-<UTC-timestamp-no-colons>` (e.g.
`state.json.corrupt-20260702T180411Z`) and a fresh `empty_state()` is
returned and used for that run.

**What this means operationally**: after a quarantine event, `state.json`
starts fresh (empty `issues`/`prs`/`events`) — but nothing on GitHub was
touched, and none of the per-issue/PR artifact files (`worker-prompt.md`,
`review-decision.json`, etc.) are affected, since they live in separate
files. `roll-call` will still correctly show live GitHub state because it
re-queries `gh`, not the (now-empty) cache. To recover the lost projections:

1. Find the quarantined file: `Get-ChildItem .var\charlie-work\state.json.corrupt-*`.
2. Inspect it for forensics (what was in flight, what the last few `events`
   entries were) — it's valid enough to eyeball even if it failed strict
   JSON parsing (truncation usually cuts off the tail).
3. Do **not** delete it silently — it's your only record of the interrupted
   write. Move it aside for later analysis once you've extracted anything
   useful.
4. Re-run `charlie intake` and `charlie roll-call` to rebuild the
   `issues`/`prs` projections from live GitHub + existing artifact files;
   `review-decision.json` files under `prs/pr-<n>/` are untouched and remain
   the merge-gate authority regardless of what's in `state.json`.

Corruption is almost always caused by a process kill mid-write; the
temp-file-then-`replace` atomic write in `save_state()` makes an actually
torn write on the *final* file rare, but does not protect a write that
never got past the temp-file stage or a manually edited file.

## Reconcile for drift

`charlie mop-up` detects drift between GitHub's actual state and the
orchestrator's recorded labels/state — the concrete, observed gap being a PR
merged outside `merge_ready()` (e.g. a human clicking "Merge" on GitHub
directly) whose issue is still labeled `agent:in-progress` because the
`merged` label transition never ran.

```powershell
charlie mop-up          # read-only: reports label and State cache drift, repairs nothing
charlie mop-up --fix    # repairs labels/state for the detected drift
```

Without `--fix` (and under `--dry-run`, with or without `--fix`) it repairs
nothing and has no host effects: it sends no signal to any Worker process and
does not write, stamp or unlink any Worker Sidecar. Read-only mop-up
therefore reports label and State cache drift only; it does not list dead or
launch-stalled Workers. Use `charlie roll-call` to see dead Workers (its
`workers` section shows health for every live Sidecar). With `--fix` it
repairs labels through the same `labels.transition`
edges the normal pipeline uses and rewrites `state.json` from a fresh copy
(never an in-place mutation). Drift kinds detected: PR merged outside the
orchestrator, PR closed-unmerged with active labels still set, a `state.json`
PR entry GitHub no longer knows about, an issue with active labels but no open
PR, and contradictory label sets (a terminal label alongside active ones).
With `--fix`, Reconcile itself also sends no signal to a Worker process: the
launch-stall Tripwire belongs to the Supervisor in each Repo pass, and dead
Workers are handled by the dead-worker sweep that `--fix` runs first.

Live `--fix` first runs the dead-worker sweep (the same one each Repo pass
runs) under `supervisor.lock`, so a dead Worker's issue is relabelled,
escalated by the Restart intensity cap, parked or salvaged exactly as on a
Repo pass, with the sweep's Events; the JSON result then carries
`dead_workers_reaped`, the list the sweep returned. `--dry-run` and read-only
mop-up skip it.

## Rework-cap behavior

Configured via `review.max_rework_cycles` (default `2` in `config.py` and in
both shipped `examples/*.yaml` profiles — "iteration past ~2 rounds thrashes"
per the operator decision recorded in `config.py`'s `ReviewConfig`
docstring). `record_review()` reads and increments a **durable per-PR
counter** — `state["prs"][<pr_number>]["request_changes_count"]` — and bases
the escalation decision on that field. This counter is intentionally **not**
derived from `state["events"]`: `append_event` truncates the events log to
`state.DEFAULT_EVENT_RING_SIZE` (2000) entries, so on a busy repo that eviction could silently
reset an events-derived count and allow a PR to rework indefinitely instead of
escalating. The durable counter survives the events log rolling over. Practical
implication: **the count is per-PR, not per-issue** — if a rework cycle
requires closing a PR and opening a fresh one for the same issue (branch
unrecoverable), the cycle count resets, because it's keyed by
`pr_number`. Worker prompts (`rework.md`) explicitly instruct workers to
update the existing PR rather than open a new one for exactly this reason.

## Test-adequacy gate behavior

Configured via `test_adequacy.enabled` (default `False` in `config.py` and in
both shipped `examples/*.yaml` profiles — opt-in by default). When enabled, the
gate runs a deterministic structural check in `OrchestratorApp.review()` before
packet generation: if the diff adds product code with zero test files touched,
the gate auto-records a `request_changes` decision (bypassing the LLM reviewer)
and routes to rework. This Tier-1 hard gate is self-correcting — a "pure skip"
PR automatically reworks without waiting on an LLM review round. When the gate
passes (tests present or exempt), the review packet includes a "Test-adequacy
facts" section with metrics (added product/test LOC, assertion count, untested
files) and the LLM reviewer receives a stricter written rubric for evaluating
test quality (behavior-coverage table, hollow-test heuristics, exemption
scrutiny). Practical implication: **when enabled, the gate is advisory to the
LLM reviewer (Tier 2) but hard-blocking for pure-skip failures (Tier 1)** — a
PR with no tests and no exemption claim never reaches the LLM, while a PR with
tests present gets the facts block and rubric but the LLM still decides
approval.

## Collect-only gate operator exemption

The `Collect-only gate` required check (issue #1538) fails a PR that deletes,
renames, or shrinks the multiplicity of collected tests. Some of those
changes are legitimate — deleting a feature's tests with the feature, fixing
a misnamed test, renumbering parametrization ids. Issue #1686 adds an
operator-only escape hatch: the `collect-gate-exempt` PR label (configurable
via `labels.collect_gate_exempt`).
When the bound issue body names `collect-gate-exempt` and the Collect-only
gate is the PR's only failed required check, the review lane does not dispatch
rework; it parks the issue on the operator queue under escalation reason
`collect_gate_exemption_needed` until the operator applies the label and the
gate turns green.

**Operator flow — two steps:**

1. Apply the label to the PR: `gh pr edit <PR> --add-label collect-gate-exempt`
   (create it once per repo with `gh label create collect-gate-exempt` —
   `charlie`'s label bootstrap also creates it since it is in
   `LabelConfig.all`).
2. Rerun the failed `Collect-only gate` job (Actions → re-run failed jobs).
   No new push is needed: the gate reads the PR's **live** labels at run
   time, never the `github.event.pull_request.labels` snapshot.

**What the label does and does not do:**

- With the label present, the gate still runs the complete comparison and
  prints every waived finding (kind + leaf name) before exiting 0 — the
  label waives the verdict, never the evidence. With no findings to waive,
  the gate says so explicitly so a stale label is visible.
- With the label absent — or if the live labels query itself fails — the
  gate fails closed: identical #1538 verdict, and the output says why the
  exemption was not granted.
- Workers cannot self-grant: only a GitHub API label applied by an
  operator counts. A PR body line, commit trailer, tree file, or PR title
  containing the label name does nothing (workers run without a GitHub
  token and cannot apply labels).
- The label is **head-agnostic on purpose**: it stays applied across
  `synchronize` pushes (nothing strips it), and each new head's gate run
  re-evaluates it against that head's findings. Remove it with
  `gh pr edit <PR> --remove-label collect-gate-exempt` when the work that
  needed it is done — the gate reports "nothing to waive" when it no
  longer does anything.
- The review packet renders a "Collect-gate exemption" section for the
  reviewed head: whether the label is applied, exactly which findings were
  waived (read back from the gate job's log, head-verified), or a warning
  that the label is present but no waiver evidence could be confirmed —
  missing evidence is never presented as a waiver.

## Worktree cleanup gone wrong (junction hazard)

**The hazard**: worker worktrees created by `worktree.create_worktree()`
(used by `claude_code.py`) can share one dev+eval
virtualenv via a Windows junction (or symlink elsewhere) at
`<worktree>/.venv`. A junction is a reparse point — following it is
transparent to most tools. **`git worktree remove --force` and `rm -rf`
both follow the junction into the real shared `.venv` and recursively
delete its contents**, corrupting every other live worktree that shares it,
because they all point at the same target directory.

**Never do this**:

```powershell
# WRONG — if <worktree>/.venv is a junction, this deletes the SHARED venv
Remove-Item -Recurse -Force .var\charlie-work\worktrees\agent-issue-565
git worktree remove --force .var\charlie-work\worktrees\agent-issue-565
```

**Correct teardown order** (what `worktree.remove_worktree()` does
internally — mirror this by hand if you must clean up manually):

1. Check whether `<worktree>/.venv` is a junction/reparse point (`Get-Item
   <worktree>\.venv | Select-Object LinkType,Target`, or in Python,
   `worktree.is_junction(path)`).
2. If it **is** a junction: unlink the reparse point itself, not its
   target — `[System.IO.Directory]::Delete("<worktree>\.venv")` in
   PowerShell (deletes the link, not the folder it points to) or
   `os.rmdir(venv_path)` in Python (Windows `rmdir` on a junction removes
   the link).
3. If it is a **real directory** (not a junction — a worker cold-built its
   own venv instead of linking), only `rm -rf` that specific worktree copy;
   never touch it if you're unsure without checking `LinkType` first.
4. Only then run `git worktree remove <path>` (add `--force` if git
   complains about untracked changes you're intentionally discarding).
5. If `git worktree remove` still fails, run `git worktree prune` to clear
   stale metadata — `remove_worktree()` does this automatically on failure.

**If you already ran the wrong command and corrupted the shared venv**:
every other worktree pointing at that `.venv` junction target is now
broken. Recreate the shared venv from scratch (`uv sync` in a clean
location) and re-link surviving worktrees, or simply tear down and recreate
every active worktree — there is no partial-recovery path once the target
directory's contents are gone.

## Worker worktrees on the host I/O volume

When ci-fleet's host I/O manifest is present and valid (`runner_allocation.host_io_manifest`,
else `CI_FLEET_HOST_IO_MANIFEST`, else ci-fleet's default path) and its volume is mounted,
charlie-work moves worker I/O onto that volume:

- New worktrees go under `<worker_root>/<repo directory name>/worktrees`.
- Every worker launch gets `UV_CACHE_DIR=<worker_uv_cache>`, so `uv` hardlinks
  from the cache instead of copying. An operator `claude_code.worker_env` key
  still wins.
- The per-session temp dir needs nothing: it lives inside the worktree
  (`.var/worker-tmp`), so it moves with it.

`charlie doctor` shows which root is active on its `worktrees root` line, and
why the volume is not in use when it is not.

**Precedence.** An explicit `claude_code.worktrees_dir` beats the manifest
(and then `UV_CACHE_DIR` is not set either). The manifest beats the
`runtime.state_dir` default.

**Kill switch.** Set `claude_code.host_io_worktrees: false` and restart the
daemon. New worktrees go back to the default root, and the ones on the volume
are still found by branch, because git registers them.

**Fallback.** If the manifest is unreadable or the volume is missing, the
default root is used for that resolution. charlie-work logs a warning and
`doctor` names the reason. Nothing is raised, and ci-fleet's own
`host_io_fallback` event reports the volume problem.

**The old root.** Worktrees created before the switch stay where they are.
`worktree-clean` and the tick's cleanup sweep the old root as well as the new
one until the old root is empty. `doctor` shows the old root and its entry
count while that lasts. Nothing needs to be moved by hand.

**Host-load governor.** Worktrees on the volume carry no `.var/charlie-work`
path marker, so while the volume is in use the dispatch governor also scopes
its pytest-load reading to `<worker_root>`. Suites in every repo's volume
worktrees are counted, as they were under the default layout.

**Cutover marker.** The first live dispatch on the volume writes
`<fleet_dir>/host-io-worker-cutover.json` (`{"schema": 1, "cutover_at": ...}`).
ci-fleet's worker A/B analysis uses it to split before and after. Do not
delete it; if it is deleted, it is rewritten with a later time, and the A/B
then compares the wrong windows.

**Two repos with the same directory name** would share
`<worker_root>/<name>/worktrees`. Give one of them an explicit
`claude_code.worktrees_dir`.

## Local host saturation ceiling (claude-code adapter)

The `claude-code` adapter runs every worker as a **local** `claude -p` process
in its own worktree on the *same machine* — unlike the Devin adapters, whose
sessions execute in Devin's cloud VMs. (The `command` adapter can also run
locally; if its `dispatch_command` spawns a host-local worker the same ceiling
applies, but charlie can't inject the cap into an operator-supplied command —
bound xdist inside that command yourself.) So a `default_limit`-wide wave puts K
full worker toolchains (each running the repo's tests, and often a heavy
eval/ML import stack) on one host at once. The throughput ceiling here is
**CPU/RAM oversubscription, not the shared-venv junction** — the junction is a
*cleanup* hazard (see the section above), never a runtime bottleneck; a reparse
point is transparent to reads.

The dominant stall is stacked `pytest-xdist` pools. A suite whose `addopts`
carries `-n auto` spawns one worker **per core** on *every* invocation —
including the small targeted runs a worker does for a one-file change. K
concurrent worktrees each doing that is K × cores test processes on a
cores-count box; add each worker's eval-stack RSS and the machine pages into
swap and stalls long before any worker-CLI quota is hit.

Mitigations (the fleet is charlie-work's, but the test config is the
*consumer* repo's — that's where these land):

- **Bound xdist so `default_limit × n ≈ physical cores`**, not `-n auto`. On an
  8-core box with the default 3-wide fleet, `-n 2` (→ 6 workers) leaves
  headroom; `-n auto` (→ 16 × 3 on a 16-thread box) does not. The claude-code
  adapter enforces this at the launch boundary: set
  `claude_code.worker_env: {PYTEST_XDIST_AUTO_NUM_WORKERS: "2"}` (the shipped
  example already does) and every `pytest -n auto` a worker runs is capped to 2
  without editing the suite's `addopts` — CI never sees the var, so it keeps
  every core. Size the value so `default_limit × value ≈ physical cores`. The
  var only governs `-n auto`/`-n logical` resolution — an explicit `-n N` (in a
  worker command or the suite's `addopts`) is not bounded, and a consumer
  `conftest` `pytest_xdist_auto_num_workers` hook overrides it; that's why the
  worker-prompt discipline (below) is the complementary half, not redundant.
- **CI is the gate; local is targeted verify.** Workers should run only the
  tests covering their diff (plus any fast schema/migration guard set) locally
  and delegate full-suite correctness to the CI matrix. `worker_claude_code.md`
  instructs this; reinforce it in the consumer's `CLAUDE.md` canonical test
  command.
- **Exclude the worktrees root from Windows Defender real-time scanning** — it
  re-scans the shared tree on every file touch across all K workers and is the
  single biggest Windows multiplier. From an *elevated* PowerShell:
  `Add-MpPreference -ExclusionPath '<worktrees-root>'` (check first with
  `Get-MpPreference | Select-Object -ExpandProperty ExclusionPath`, which itself
  needs admin).
- **Per-worktree venvs are the default for `claude-code`** (the
  `claude_code.venv_source` option is `null` by default). Each worker builds its
  own isolated `.venv` inside its worktree, which is the only safe choice for a
  shell-capable worker that can run `uv sync` — a shared-venv junction lets a
  worker rewrite the shared venv's editable-install `.pth` to point at the
  worktree and corrupt the operator's `charlie` CLI. If you explicitly set
  `claude_code.venv_source`, you are opting back into the junction and the
  cleanup hazard described above; bound parallelism with `PYTEST_XDIST_AUTO_NUM_WORKERS`
  instead of disabling isolation.

Those are *static* bounds — they shape how much load each worker adds, but a
worker-count budget alone cannot see load the fleet did not create (CI runs on
the same box, other repos' fleets, a sibling repo's test suite). Issue #1843 added the
dynamic counterpart, recalibrated by #1903: before launching a worker, the
dispatch governor measures live `pytest` process trees on the host and applies
two clamps:

- `dispatch.host_load_max_pytest_trees` (default: `cpu_count // 2`) — the
  governor. Each launch adds about one suite, so the pass's dispatch limit
  clamps to the remaining *suite* headroom `cap − live_trees`: a partial grant
  near the cap rather than a hard 0.
- `dispatch.host_load_max_pytest_processes` (default: `cpu_count × 3`) — the
  fan-out brake. A raw process count scales with `-n`, not with real load
  (the #1903 miscalibration: the old `cpu_count` default tripped at ~2
  ordinary suites on the 16-core fleet host), so this term only trips when
  the total count *strictly exceeds* the threshold — its job is catching a
  single suite run at pathological width, which a tree count cannot see.

Both counts are scoped to **orchestrator-attributable** trees (issue #1943):
a suite only counts when some process in it — or some ancestor in the
snapshot — names a managed path in its command line (the
`.var/charlie-work` state-dir convention, the repo's resolved
state/worktrees roots, and every fleet-registered `state_dir`). Suites that
leave no such trace — CI-runner jobs under `C:\actions-runners\*`, ad-hoc
developer runs — feed neither count, so they can no longer brake dispatch
for a repo they do not belong to.

Set either knob to `0` to disable that term, or both to `0` to skip the probe
entirely. A deferred launch writes a `dispatch_backpressure` event
(`clamped_by: "host_load"`, with the measured process/tree counts, both caps,
and `host_load_term` naming the binding term) to the repo's `events.db`, and a
failed measurement fails *open* — dispatch proceeds — with a rate-limited
`host_load_unavailable` warning instead of a silent missing clamp.

### Tool allowlist and MCP isolation (claude_code, #2836)

Every Claude Code session the fleet launches (workers and reviewers) launches
with a hostile-adjacent tool surface reduced to what its role actually used:

- `claude_code.worker_tools` — default `Bash,Read,Edit,Write,Grep,Glob,Monitor,TaskStop`,
  pinned via `--tools` on every worker launch.
- `claude_code.reviewer_tools` — default `Bash,Read,Grep,Glob,Write`, pinned on
  every reviewer launch (and on the quota probe).
- `claude_code.isolate_mcp` — default `true`. Appends `--strict-mcp-config
  --mcp-config {"mcpServers":{}}` (no MCP servers) to the launch argv and sets
  `ENABLE_CLAUDEAI_MCP_SERVERS=false` in every sanitized worker environment, so
  claude.ai connectors never load either.

Together this removes the operator's user-scope MCP servers (GitHub remote-MCP
*write* tools, Gmail's `create_draft`, Drive, Calendar) from sessions that read
attacker-controlled issue text under `bypassPermissions`, and cuts the unused
tool-schema block (~40k of the ~57k default first-call context) off every API
call. Workers and reviewers do their GitHub reads through `gh` in Bash; no
prompt references MCP tools. Dropped *built-in* tools reviewers had used but
no longer get: **PowerShell, WebFetch and Agent** — a review that genuinely
needs one of them must argue for it in code, not widen the pin silently.

**Kill switches.** Setting `claude_code.worker_tools` (resp.
`claude_code.reviewer_tools`) to the empty string `""` removes the `--tools`
pin (the CLI default tool set loads); `isolate_mcp: false` restores ambient
MCP/connector loading and leaves `ENABLE_CLAUDEAI_MCP_SERVERS` unset. The
doctor's "claude-code worker tool scope" check reports the effective worker
scope and warns on the two worker-side opt-outs (`worker_tools: ""` and
`isolate_mcp: false`); it inspects only the worker launch, so
`reviewer_tools: ""` is **not** reported. A caller-supplied
`claude_code.command` cannot widen the scope: any `--tools`/`--mcp-config` it
carries is stripped and the configured scope re-pinned. The
`merge_preflight_hook.py` `mcp__github__merge_pull_request` guard stays in
place unchanged.

### Host test-slot pool (`test_slots`, issue #2124)

Dispatch admission only bounds how many sessions *start*; after that each worker
picks when to run a wide suite. The slot pool bounds it at execution time:
`S = cpu_count // width` fixed-width slots (default width 4 -> 4 slots on 16
cores), each an OS file lock under `%LOCALAPPDATA%\charlie-work	est-slots\`
held for the life of one wide suite. A killed holder frees its slot; there is no
lease, heartbeat, or daemon. Slot 0 is the merge gate's alone; agent suites share
slots `1..S-1`, so the gate never queues behind workers.

- Enforced by `plugins/test_slot/test_slot_plugin.py`, a standalone pytest plugin
  armed through `worker_env` (`PYTEST_PLUGINS` + `PYTHONPATH`) for every worker
  and through the launch env for the gate. Only a run collecting at least
  `min_items` (default 300) takes a slot, so targeted runs never wait.
- Waiting prints `test-slot: waiting (N held, M queued)` every 30s. After
  `wait_timeout_seconds` (default 480, under Claude's 10-minute Bash ceiling) the
  run exits **75** with `test-slot: host busy; retry or run targeted tests` and a
  `test_slot_wait_timeout` event is recorded on the next loop pass.
- Config is host-wide (global config only): `test_slots.enabled` (default on; the
  kill switch), `width`, `min_items`, `wait_timeout_seconds`.
- Self-hosted CI runners run on this host but are provisioned by `ci_fleet`, not
  this repo: to draw from the same pool, give the runner service the same
  `PYTEST_PLUGINS`/`PYTHONPATH`/`CHARLIE_TEST_SLOT_*` environment (see
  `charlie_work.test_slots.arm_env`). Until then CI suites are unmetered.

## Shared-venv isolation for devin-shell

Per-worktree venvs are also the default for `devin-shell` (the `devin.venv_source`
option is `null` by default, issue #112). The `devin --prompt-file ... --print`
worker has a full shell and can run `uv sync`, so a shared-venv junction would
let a worker rewrite the shared venv's editable-install `.pth` to point at its
own worktree. Any other worktree that later runs `python -c "import <pkg>"` (or
`uv run --active python ...`) silently imports that worktree's code, producing
fabricated verification results. If you explicitly set `devin.venv_source`, you
are opting back into the junction and the cleanup hazard described above; keep
per-worktree isolation unless you have a specific reason to share a venv.

## GitHub credential isolation for workers (issue #502)

Workers must not be able to merge their own PRs. The orchestrator's adversarial
review gate is the only sanctioned path to `main`, so a worker that inherits the
orchestrator's admin-scoped credentials can bypass review entirely by running
`gh pr merge` itself.

`sanitize_env()` (`env_sanitize.py`, shared by the `devin-shell` and `claude-code`
adapters) closes both channels `gh` uses to resolve an
identity:

- **Environment tokens.** `GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, and
  `GITHUB_ENTERPRISE_TOKEN` are stripped from the worker's base environment.
- **Stored credentials.** `GH_CONFIG_DIR` is forced to a worktree-local empty
  directory (`<worktree>/.var/gh-config`), created on demand, so `gh` cannot fall
  back to the orchestrator's `gh auth login` state via the platform-default
  config path.

**Operational consequence: workers have no `gh` authentication by default.** This
is intentional, but it means any worker task that needs `gh` — reading issue
comments, pushing via the `gh` credential helper, opening its own PR — will fail
with an auth error unless you supply a credential explicitly.

To give workers a scoped credential, set a **narrowly scoped** PAT in the
adapter's `worker_env`:

```yaml
devin:
  worker_env:
    GH_TOKEN: "<scoped-PAT>"
claude_code:
  worker_env:
    GH_TOKEN: "<scoped-PAT>"
```

`worker_env` is merged **after** `sanitize_env()`, so an explicit value wins over
sanitization while the orchestrator's own token still never reaches the worker.
That merge order is load-bearing and covered by
`test_launch_passes_operator_scoped_gh_token_through`.

Scope the PAT to the minimum the worker actually needs, and specifically **do not
grant it merge rights on protected branches** — a token with merge permission
reopens exactly the bypass this control exists to prevent. The tripwire below
will catch such a merge after the fact, but it cannot prevent it.

**Post-merge tripwire.** Prevention is not assumed to be airtight, so every
`loop()` pass also scans recently-merged PRs on the worker branch prefix and
flags any whose merged head SHA is not covered by an `approved`
`review-decision.json` (`_detect_unauthorized_merges()`). Findings surface in the
pass's `errors` bucket. Treat one as a security event: identify which credential
performed the merge before re-arming anything.

The tripwire has two dedupe layers so a control that can never go quiet is not
allowed to bury new signal in constant noise:

1. **Pre-arming baseline** (`unauthorized_merge_baseline` in `state.json`,
   issue #510): the first pass records which uncovered merges already predate
   the control and reports nothing. Every later pass reports only merges absent
   from that baseline.
2. **Post-arming acknowledgment** (`unauthorized_merge_acknowledged` in
   `state.json`, issue #673): a post-arming finding that has been triaged (root
   cause fixed, issue filed, or confirmed benign per the #634 audit taxonomy)
   is acknowledged once and then stops pinning `ok=False` on every subsequent
   pass. Acknowledgment is never automatic — it requires an explicit action:

   ```
   charlie tripwire ack <pr> --reason "root cause fixed in #N" [--by <operator>]
   ```

   A non-empty `--reason` is mandatory. Re-acking the same PR updates the
   record (new reason/by/timestamp) rather than duplicating. The ack and its
   audit trail (who/why/when) are recorded as an
   `unauthorized_merge_acknowledged` event in `state.json` and `events.db`.

## Fleet: cross-repo dispatch

The fleet layer extends the single-repo orchestrator to operate across multiple
registered repos under a global concurrency budget. This is not a daemon — it
is invoke-per-pass, matching the hub-and-spoke model in ARCHITECTURE.md.

**Registry location**: The fleet registry lives at a user-level path:
- Windows: `%LOCALAPPDATA%\charlie-work\fleet.json`
- POSIX: `${XDG_STATE_HOME:-~/.local/state}/charlie-work/fleet.json`

The registry (`fleet_registry.py`) tracks each registered repo by
`name_with_owner` (resolved via `gh repo view`) and stores:
- `repo_root` (absolute path to the worktree)
- `config_path` (orchestrator.config.yaml location)
- `state_dir` (.var/charlie-work location)
- `first_seen` / `last_seen` timestamps

Registration happens automatically on every command that loads config
(`intake`, `dispatch`, `loop`, etc.) via `touch_repo()`. If `gh repo view`
fails (offline, not a GitHub repo, gh missing), registration is silently
skipped for that invocation.

**Global budget**: `fleet.global_max_concurrent_sessions` caps total live worker
sessions across all registered repos. This is a worker-count budget only — it
does not bound CPU or RAM. The governor applies this cap at every dispatch
path alongside the per-repo `dispatch.max_concurrent_sessions` cap
(`_apply_concurrency_governor()` in `workflow.py`).

**Per-harness budget**: `fleet.max_concurrent_sessions_by_harness` (issue #2757,
default empty = off) scopes a ceiling to the provider quota it protects, e.g.
`{devin-shell: 3}` for a shared Devin account, while
`global_max_concurrent_sessions` stays the host-level total across every harness.
Without it a free-model worker (say an `opencode` chain entry) occupies a slot
sized for the Devin ceiling. The live count per harness is derived from session
sidecars through the harness registry's `adapter_kind`, measured under the fleet
lock. After role-chain selection, a launch whose entry is on a full harness falls
through to the next entry with room; with none left it is clamped to zero and the
`dispatch` event reports `clamped_by: harness_max` plus
`harness_concurrency_limits` / `harness_live_session_counts`. A state.json "ghost"
(live pid, no sidecar) has no known harness, so it counts toward the total only.
The rescue tier launches on its configured harness and is not bounded per harness.

**Reviewer budget**: `fleet.global_max_concurrent_reviews` (issue #2084, default
`0` = disabled) is the same kind of cap for live *reviewer* sessions across all
registered repos -- a separate budget from the worker one, stacking on the
per-repo `review_dispatch.max_concurrent_reviews`. Use it when the reviewer
harness has its own provider rate limit (e.g. `devin-shell` reviewers) that the
per-repo caps, summed, would exceed. Review dispatch launches at most
`min(per-repo capacity, fleet_max - fleet_live)` reviewers per pass, under the
fleet launch lock; the `dispatch_reviews` result and the `review_dispatch_claim`
/ `review_dispatch` events carry `fleet_review_concurrency_limit`,
`fleet_live_review_count`, `fleet_available_review_slots`, and `clamped_by:
fleet_max` when the fleet cap bound the launch. A held lock defers the pass with
`deferred_reason: fleet_lock_held` (`dispatch_deferred`, then `dispatch_starved`
after 3 in a row, lane `dispatch_reviews`). The knob is read from the layered
config every pass -- no supervisor restart needed.

**Devin reviewer exec-rejection resume**: `review_dispatch.review_exec_rejection_max_resumes`
(issue #2090, default `2`, `0` = disabled). A headless `devin-shell` reviewer whose exec
is refused ends its session with no verdict (`review_verdict_missed`, cause
`reviewer_exec_rejected`). The reaper instead relaunches the *same* Devin session
(`devin --resume <id> --print`, id from `devin list --format json` in the review checkout)
with a nudge naming the allowed commands, up to this many times per dispatch, emitting
`review_exec_rejection_resumed` (`pr_number`, `attempt`, `session_id`). The resumed process
takes over the same sidecar and review slot, so neither the per-repo nor the fleet reviewer
cap counts it twice. `review_verdict_missed` is recorded only when resumes are exhausted; a
resume that cannot launch (no session id, checkout gone, relaunch error) emits
`review_exec_rejection_resume_failed` and falls back to the miss. Read every pass; no restart.

**Scoped claim**: The fleet budget bounds worker *count*, not CPU. When running
the fleet across multiple repos on one host, you must still respect the
cross-repo xdist discipline from the Local host saturation ceiling section
above:

```
sum(repo.default_limit) × PYTEST_XDIST_AUTO_NUM_WORKERS ≤ physical cores
```

Today's per-repo guidance only bounds one repo at a time; the fleet multiplies
the risk. If you have 3 repos each with `default_limit: 3` and each worker
runs `pytest -n auto` on a 16-core box, that's 16 × 3 × 3 = 144 test processes
simultaneously. Set `claude_code.worker_env: {PYTEST_XDIST_AUTO_NUM_WORKERS: "2"}`
globally (via the fleet config layer) or per-repo to keep the total under
physical cores.

**Fleet commands**:

- `charlie fleet status` aggregates status across all registered repos (reads
  the registry, calls `OrchestratorApp.status()` per repo with `dry_run=True`,
  and returns a combined JSON or human-readable report).
- `charlie fleet work [--limit N] [--repos owner/a,owner/b]` runs a
  dispatch-only wave across the registry (`fleet_dispatch.fleet_loop`,
  `work_only=True`).
- `charlie fleet bash-rats [--limit N] [--repos …] [--merge/--no-merge]` runs
  the full intake→work→review→merge loop per repo.
- `charlie fleet supervise` runs the continuous fleet supervisor (delta-polled
  passes plus a `full_pass_interval_seconds` fallback); `charlie fleet
  supervise-loop [--max-relaunches N] -- [supervise args]` wraps it and
  relaunches immediately when the supervisor exits to pick up new code. This
  pair is what the `charlie-fleet-pass` scheduled task runs hidden.
- `charlie fleet stop [--drain]` writes a stop-request marker the running
  supervisor honors between passes — see "Stopping and restarting the
  scheduled fleet" below.

> **Previewing a fleet pass.** `charlie --dry-run fleet bash-rats` and
> `charlie --dry-run fleet supervise` gate the self-deploy step, so they do not
> fast-forward-pull `origin/main` into the running checkout or `uv sync` its venv;
> they report what the deploy *would* do instead.
>
> On builds predating that fix (issue #613) they did both, on every invocation —
> and because moving the deployed checkout's HEAD terminates a running supervisor
> by design (drift exit), a "preview" typed while diagnosing a fleet problem could
> deepen it into an outage when the watchdog task was disabled. If you are on such
> a build, preview with `charlie --dry-run runners allocate` or the read-only
> `charlie fleet status` instead.

`fleet work` / `fleet bash-rats` walk the registry oldest-`last_seen`-first (or
the explicit `--repos` order), enforce both the per-repo
`dispatch.max_concurrent_sessions` and the fleet-global cap at every dispatch
path, isolate per-repo failures (a broken/moved repo never aborts the sweep),
and emit a consolidated attention digest at the end of the pass
(`data.digest`: needs-attention event count + orphan-sweep calls).

### Deprecated-config-key retirement

Deprecated config keys live in one registry —
`config_deprecations.DEPRECATED_CONFIG_KEYS` — which is the only place a key
is declared deprecated. Reading a registered key from any config layer emits a
`config_key_deprecated_read` event (section, key, source path, replacement),
so live usage stays visible in `events.db` even before retirement is due.

Once per fleet pass, the retirement sweep
(`config_retirement_sweep.run_config_retirement_sweep`) re-reads every config
layer of every registered repo — the user-global `<fleet_dir>/config.yaml` plus
each repo's `orchestrator.config.yaml`, whether the file is tracked or an
untracked local override — and checks whether each registered key still appears
anywhere. Presence is derived from the files themselves, never from the event
log, so a repo that has not run a pass recently still counts as a user. Each
pass also writes a `config_retirement_sweep` event recording the layers
checked and where each registered key is still set.

The sweep keeps a fleet sidecar (`config_retirement_state.json` in the fleet
dir) recording the first pass on which a key was absent everywhere.
Reappearance resets that timestamp. Once the key has stayed absent for
`runtime.config_retirement_quiet_days` (default `7`; `0` retires on the first
clean pass), the sweep marks the registry entry's `removal_issue` Ready via the
normal label edge, posts one comment listing the repos and layers checked plus
the quiet-window start, and emits `config_key_retirement_armed`. Arming is
idempotent — a closed or already-Ready issue is left alone.

The sweep fails closed on unverifiable layers: a layer file that exists but
cannot be read or parsed, and a registered repo whose `repo_root` is missing
or unreachable (or absent from the registry entry), count as *unproven* rather
than absent — the quiet window holds and the key cannot arm until every
registered repo's layers read cleanly or the stale entry is pruned.

If the key reappears after arming, the sweep emits
`config_key_retirement_regressed` and comments again naming where it came back,
but keeps the Ready label — a worker may already be running the removal.
`--dry-run` passes report `would_arm` in the summary without touching the issue
or the sidecar.

### Stopping and restarting the scheduled fleet

The production deployment runs the supervisor hidden — the
`charlie-fleet-pass` scheduled task launches
`wscript → powershell → cmd → uv → fleet supervise-loop → fleet supervise`
(`scripts/fleet-pass-hidden.vbs` / `scripts/fleet-pass.ps1`). There is no
console attached to the real supervisor, so **Ctrl+C cannot reach it**, and
`Stop-ScheduledTask` kills the whole process tree, live workers included.
Use the marker command instead:

- `charlie fleet stop` writes `fleet-stop-request.json` into the fleet dir.
  The supervisor exits at its next pass boundary (within
  ~`poll_interval_seconds`) and records `supervisor_exited` with reason
  `operator_stop`. **Live workers are untouched** — they keep running and
  are adopted/reaped by the next supervisor.
- `charlie fleet stop --drain` sets `drain: true` in the marker. The
  supervisor keeps running passes that reap and finalize in-flight work but
  dispatches nothing new (fresh workers, rework, and review workers are all
  suppressed), then exits once the live-worker count reaches zero, recording
  `supervisor_exited` with reason `operator_stop_drained`. To stop a
  draining fleet immediately, run `charlie fleet stop` (a plain request
  overwrites the drain marker).

The marker is consumed by the supervisor that honors it. A request written
while no supervisor is running stays pending and takes effect on the next
start — it is not silently dropped. `fleet supervise-loop` also consults the
marker before honoring a child's restart request, so a stop that races a
self-deploy cannot bounce the supervisor back up.

**Keeping the fleet stopped**: because the marker is consumed on honor, the
task's 5-minute trigger relaunches a clean supervisor on its next tick. To
keep the fleet down (e.g. for `uv cache prune` or host maintenance), disable
the task *first*, then stop:

```powershell
Disable-ScheduledTask -TaskName charlie-fleet-pass
charlie fleet stop --drain   # or: charlie fleet stop
# ... maintenance ...
Enable-ScheduledTask -TaskName charlie-fleet-pass
```

`charlie fleet stop` reports whether the task is armed, so an armed task is
called out in the command's own output.

**Pausing (preferred, #1776)**: `charlie fleet pause [--reason TEXT]` writes a
persistent `fleet-pause.json` next to `fleet.json`. The supervisor reads it at
the top of each loop iteration (between passes, never mid-pass), stamps
`exit_code`=5 / `exited_at` on the heartbeat, and exits without killing
anything. A fleet pass already under way keeps walking the registry until it
ends, but **launches no new workers once the flag exists** (#2766): every
worker launch goes through the launch gate
(`worker_launch_gate.issue_worker_launch_permit`), which reads the flag fresh
and defers with `deferred_reason: fleet_paused` (a `dispatch_deferred` event,
`lane` `dispatch` / `dispatch_rework` / `local_dispatch_rework`, with
`paused_at` and `pause_reason`). Running workers, in-flight reviews, reconcile
and salvage are untouched; the issue stays queued and launches after
`fleet resume`. `scripts/fleet-pass.ps1` refuses to launch while the flag
exists, so the scheduled task stays enabled and the pause survives
reboot/logon. No `Disable-ScheduledTask`, no PID kills. `charlie fleet resume` removes the flag
and the next tick relaunches. `fleet status` reports the pause while it is set.
The one-shot pass entrypoints (`fleet bash-rats`, `fleet work`, per-repo
`bash-rats` and `work`) honour the same flag (#2660): while it exists they run
no `self_deploy()` and dispatch nothing, log a warning naming `fleet-pause.json`,
and exit 5 (`EXIT_FLEET_PAUSED`), so an external scheduler cannot launch work
into a paused fleet. A deliberate operator one-shot passes `--ignore-pause`
(`charlie fleet bash-rats --ignore-pause`), which runs, logs the override, and
also stands the launch gate down for that process so the one-shot can start workers.
**A pause also freezes runner allocation** (same supervisor pass) at the last
converged parked floor. To verify a pause, check that no new supervisor starts
for one full watchdog window, not just that the process is gone.

**Restarting**: re-enable the task (the next tick relaunches
`supervise-loop`), or run `uv run charlie fleet supervise-loop` in a visible
console — Ctrl+C there is handled cleanly: the wrapper logs one line and
exits without a traceback, leaving its supervisor child (and any workers)
running; follow with `charlie fleet stop` to stop the child too.

## Main sync: local mains follow origin

Once per full supervisor pass (after `self_deploy`, skipped while draining), the
supervisor brings every `fleet.json` repo's **primary checkout** up to
`origin/<default>`, except its own checkout (`orchestrator_root()`, owned by
`self_deploy`). Design: `docs/specs/main-sync.md`.

- **What it does:** a working-tree `merge --ff-only` when the default branch is
  checked out, or a compare-and-swap `update-ref` when another branch is. Anything
  unsafe is skipped with a reason in that repo's `events.db` (`main_sync_skipped`:
  `blocked`, `diverged`, `unrelated_history`, `shallow_history` (dry run only),
  `checked_out_elsewhere`, `rebase_in_progress`, `index_locked`, `detached_head`,
  ...), logged once per sha pair.
  A shallow clone is unshallowed by main-sync's fetch, once.
- **Kill switch:** `main_sync: {enabled: false}` in `<fleet_dir>/config.yaml`
  (everywhere) or in one repo's `orchestrator.config.yaml`.
- **Dependencies:** never touched unless the repo opts in:

  ```yaml
  main_sync:
    post_sync_command: ["uv", "sync", "--locked"]
    post_sync_when_paths: ["uv.lock", "pyproject.toml"]
    post_sync_timeout_seconds: 300
  ```

  The command must exit 0 for the advance to stand. It should exit 75 to mean "not
  now", for example while its venv is in use. Any other exit rolls back with
  `git reset --keep` and backs off up to 60 minutes.
- **Alarms** (`main_sync_alarm`, also an `ERROR` fleet attention entry
  `main-sync <repo>`):
  - `unrelated_history`: origin was re-rooted (full clone only; a shallow graft is
    unshallowed instead); reset the checkout by hand after checking nothing local
    is lost;
  - `post_sync_failing`: 3 consecutive failures;
  - `deferred_4h`: 4h of deferral;
  - `rollback_refused`: the tree was left at the new sha with a failed post_sync.
- **Counters:** `<fleet_dir>/main-sync/<owner>__<repo>.json`; deleting one resets it.

### Marker contract (schema 1)

After a working-tree advance stands, main-sync writes
`<git-common-dir>/charlie-main-sync.json` atomically:

```json
{"schema": 1, "from": "<sha>", "to": "<sha>", "commits": 4,
 "instruction_paths": ["CLAUDE.md", ".claude/settings.json"],
 "ts": "2026-10-25T17:00:00+00:00"}
```

- `instruction_paths` lists the changed paths that a live agent session loaded as
  instructions: `CLAUDE.md`/`AGENTS.md` at any depth, or anything under a `.claude/`
  directory.
- The file is overwritten on each advance and never deleted. A ref-only update never
  writes it.
- Consumers (for example a prompt-submit hook) must treat unknown `schema` values as
  absent. Adding keys keeps `schema: 1`; renaming or removing a key bumps it.

## Supervisor: worker health & escalation

The supervisor layer runs as a sweep nested inside each pass (it generalizes
the original stalled-session watchdog #109/#136). It classifies every live
worker via the adapter-agnostic `WorkerView` abstraction
(`worker.classify_worker_health`) into a `WorkerHealth` state, applies a table
of tripwires, and escalates to `agent:human-needed` when the restart-intensity
cap is exceeded.

**Health states** (`WorkerHealth` enum in `worker.py`): a worker is classified
from multiple signals — process liveness, log-file staleness (mtime vs.
`watchdog.stall_minutes`), terminal error markers, absolute age, loop/no-
progress detection, and cumulative cost/token usage. The closed enum is
`HEALTHY`, `SLOW`, `STALLED`, `RUNAWAY`, `DEAD`, `ORPHANED`: `SLOW` is the
warn-level result of the wall-clock/loop/cost tripwires, `RUNAWAY` their
kill-level result (also the api per-session budget), and `ORPHANED` is
defined but not yet returned by `classify_worker_health` (reserved for B6a).
`charlie roll-call` surfaces these under a `workers` section (health per live
sidecar) so a STALLED / RUNAWAY / DEAD worker is visible on the next pass.

**Tripwires** (all under `watchdog.*` in `orchestrator.config.yaml`; the Stall
and Launch stall rows kill by default, the others are WARN-first until you opt in):

| Tripwire | Config knob | Default | Kill? |
|---|---|---|---|
| Stall (log mtime idle) | `watchdog.stall_minutes` | `20` | redispatch (see cap) |
| Launch stall (log frozen at the shim marker) | `watchdog.launch_stall_grace_minutes` | `5` | yes; only while the log is quiet for at most `stall_minutes`, and only when `watchdog.enabled` |
| Wall-clock age cap | `watchdog.wall_clock_minutes` / `wall_clock_kill` | `240` / `false` | only if `wall_clock_kill` |
| Loop / no-progress | `watchdog.loop_stall_multiplier` / `loop_kill` | `2` / `false` | only if `loop_kill` |
| Cost budget | `watchdog.cost_budget_usd` / `cost_budget_action` | `null` (off) / `warn` | only if action `kill` |
| Token budget | `watchdog.token_budget` / `cost_budget_action` | `null` (off) / `warn` | only if action `kill` |

The Supervisor kills a launch-stalled Worker and records `failure_kind` `launch_stalled`; the dead-worker sweep reaps it and returns the issue to Ready on a later pass.

The cost/token tripwires read cumulative usage from Claude Code's tee'd
`events.jsonl` stream (session-status API); they are inert for adapters that
don't emit usage.

**Restart-intensity escalation**: redispatch is capped by
`watchdog.max_auto_redispatch` (default `3`) within
`watchdog.redispatch_window_minutes` (default `240`). Past the cap the
supervisor stops restarting and escalates the issue to `agent:human-needed`
rather than thrashing a genuinely-stuck worker indefinitely.

Setting `watchdog.max_auto_redispatch: 0` disables automatic Rework:
every Rework candidate is escalated before a Worker is launched, to the
Operator queue, with reason `dispatch_blocked_environment`. That reason
is misleading here: no blocked environment was recorded, so there is no
stale checkout to remove. It appears because the blocked-environment
pre-check in `_dispatch_rework_impl` trips when the recorded blocks
reach the cap, and at 0 an empty list already does. To turn automatic
Rework back on, set the knob to `1` or more (or remove it to get the
default `3`), then re-queue each issue still escalated this way with
`charlie unescalate --issue <n>`.

## Scheduled invocation

The orchestrator is not a daemon — it is invoke-per-pass. Detection latency equals
invocation cadence. For continuous operation, schedule periodic invocation via
your platform's scheduler:

- **cron** (Linux/macOS): Schedule `charlie bash-rats` (single repo) or
  `charlie fleet bash-rats` (multi-repo) at your desired cadence. A commented
  crontab entry ships at `examples/schedule/charlie-fleet.cron`.
- **Windows Task Scheduler**: Import `examples/schedule/charlie-fleet-task.xml`
  with `schtasks /create /xml charlie-fleet-task.xml /tn "charlie-work fleet"`
  and adjust the `<Interval>` (e.g. `PT5M` for every 5 minutes).

Both artifacts are reference templates — adjust the interval, working
directory, and command to your setup before enabling.

## Continuous infill mode

`charlie bash-rats` now runs a **supervised foreground loop** by default.
Each iteration polls cheap local signals (session sidecar mtimes, verdict file
mtimes) and runs a full pass when something actionable changes.  A fallback
pass fires every `full_pass_interval_seconds` (default 5 min) even with no
local delta, to catch GitHub-side changes.  The loop exits automatically when
the system is fully drained (no live workers, no pending dispatches, no open
tracked PRs awaiting verdicts).

### Default mode (supervised loop)

```powershell
uv run charlie bash-rats
```

Press **Ctrl+C** at any time to exit cleanly.  The aggregate summary
(passes run, dispatched, merged, runtime) is printed on exit.

Each pass emits a compact one-line summary:

```
[HH:MM:SS] pass N: dispatched F+R, merged M, reviewed V(+S skipped), live ~K, prs-open P, errors E
```

### Single-pass mode (legacy behavior)

```powershell
uv run charlie bash-rats --once
```

Runs exactly one pass and exits, same as the old behavior.  While a
supervised loop is running, `--once` also refuses with an error (the single
supervisor lock prevents double-dispatch through the concurrency governor's
read→launch window).

### CLI knobs

| Flag | Description | Config equivalent |
|------|-------------|-------------------|
| `--poll-interval N` | Override poll interval (seconds) | `supervisor.poll_interval_seconds` |
| `--max-runtime N` | Stop after N minutes (0 = unlimited) | `supervisor.max_runtime_minutes` |
| `--once` | Single pass, then exit | — |

### Config knobs (`orchestrator.config.yaml`)

```yaml
supervisor:
  poll_interval_seconds: 20        # how often to check local signals
  full_pass_interval_seconds: 300  # fallback pass even with no local delta
  active_cooldown_seconds: 30      # sleep after a pass that dispatched/merged
  max_runtime_minutes: 0           # 0 = unlimited
```

The knobs only `charlie fleet supervise` reads — pass deadline, lane
concurrency, reap cadence, alarm thresholds, self-deploy sibling-pull and
starvation bounds — live under `fleet_supervisor:` (issue #1978). That
section is **host-wide only**, like `runner_allocation:` /
`runner_capacity_escalation:`: declare it in the global fleet layer
(`<fleet_dir>/config.yaml` — see "Where this section lives in the layered
config" below), never in a per-repo `orchestrator.config.yaml`, where it is
rejected with `ConfigError`.

```yaml
# <fleet_dir>/config.yaml — knobs only `charlie fleet supervise` reads
fleet_supervisor:
  # Bounds one fleet pass's wall-clock; the wedge watchdog treats a heartbeat
  # older than 3x this as a wedged supervisor.
  max_pass_runtime_seconds: 1800
  # Max per-repo lanes one fleet pass runs concurrently (issue #1934).
  # <= 0 falls back to the built-in default; 1 restores serial lanes.
  fleet_lane_concurrency: 8
  # Cadence of the out-of-band dead-reviewer-claim reap sweep (issue #1934).
  # <= 0 disables the scheduler.
  reap_sweep_interval_seconds: 300
  # Consecutive-failure/streak thresholds before an events.db alarm entry
  # fires; 0 disables each alarm.
  self_deploy_failure_alarm: 3
  zero_pass_alarm: 3
  wedge_kill_loop_alarm: 3
  # When true, self-deploy also FF-pulls the declared ci-fleet sibling
  # (dedicated deploy clones only — see issue #552).
  self_deploy_pull_ci_fleet: false
  # Upper bound on how long a deferred self-deploy `uv sync` may stay pending
  # under live workers before the supervisor drains dispatch (issue #1855).
  # <= 0 disables the bound.
  dependency_sync_starvation_seconds: 14400
```

Issue #1979 removed the migration window's legacy `supervisor.<key>`
fallback: a moved key still written under `supervisor:` — in any layer —
is now an ordinary unknown-key `ConfigError`.

### Detection latency

- **Local events** (worker exits/starts, verdict files written): detected within
  ~2× `poll_interval_seconds` (20 s default → ≤40 s latency).
- **GitHub-side events** (e.g. label changes made manually): detected on the
  next fallback pass (`full_pass_interval_seconds`, 5 min default).

### Lock-file behavior (scheduled invocations)

A non-blocking `supervisor.lock` in `.var/charlie-work/` prevents concurrent
invocations from double-dispatching.  If Task Scheduler triggers a new run
while a supervised loop is already running, the new invocation exits
immediately with:

```
supervisor already running (supervisor.lock held)
```

The lock is released on clean exit, KeyboardInterrupt, or process death.

### `fleet bash-rats` is unchanged

`charlie fleet bash-rats` (multi-repo, scheduled-task path) remains a
one-shot command — it calls `app.loop()` directly per repo and does not enter
the supervised loop.  The supervisor lock is repo-local, so each repo's
single-repo `bash-rats` loop is independent.

## Session-limit / quota discipline

Both non-blocking adapters (`devin_shell.py`'s `launch_devin_session()`,
`claude_code.py`'s `launch_claude_worker()`) are `Popen`-based and return
immediately; they do not enforce a concurrency limit themselves. The Devin CLI's session store (`sessions.db`) is
documented (per the extraction dossier) as **single-threaded / SQLite-
contention-limited** — do not assume parallel local Devin-shell dispatch
works reliably; serialize dispatch waves or shard across machines/profiles
if you need real concurrency.

The orchestrator enforces a code-level concurrency cap via
`dispatch.max_concurrent_sessions` (shipped in #63 and #105). The governor
`_apply_concurrency_governor()` in `workflow.py` counts live sessions at
every dispatch path (`dispatch()`, `dispatch_rework()`, and the combined
wave budget in `loop()`/`bash-rats`) and clamps the dispatch limit to the
available slots. This replaces the need for manual session-count checks
before dispatch — the governor does this automatically.

Operator discipline:

- Keep `dispatch.default_limit` (default `3`) conservative relative to your
  actual quota/rate-limit budget for whichever worker CLI you're driving.
- `doctor`'s `probe_devin()` / `probe_claude()` helpers are cheap
  `--version` checks — use them to confirm the CLI is reachable at all
  before burning a dispatch wave on a broken PATH.

## API worker operations

The `api` adapter is a third worker kind: the Claude Code CLI launched with
provider environment injected so any **Anthropic-compatible** paid-API endpoint
(Moonshot/Kimi K3, GLM, MiniMax, vLLM deployments, …) powers the session. The
entire launch/supervision stack is reused — `api_worker.launch_api_worker`
delegates to `claude_code.launch_claude_worker` with `adapter_kind="api"`, so
sidecars land as `issue-<n>.api.json`, the watchdog/supervisor treats api
workers like any other, and dead-worker reconciliation is unchanged. Selection
is whole-pass, not per-issue: set `worker.harness: api` and every issue this
pass dispatches uses the api worker. (Phase 2 of the role-config refactor
deleted the per-issue routing/fallback layer that used to send only reworks
and `complexity:high` first-pass issues to api; its launch-time budget
preflight lives on in `launch_api_worker` — see Budget operations below.)

Design reference: [docs/design/api-worker-adapter.md](design/api-worker-adapter.md).
The config dataclasses are `ApiWorkerConfig`, `ApiProviderConfig`, and
`ApiBudgetConfig` in `config.py`; the ledger is `api_budget.py`. This section
is verified against those modules, not the design spec.

### Enabling the api worker per repo

The feature is **off by default** (`api_worker.enabled: false`). Enable it by
adding an `api_worker:` section to your `orchestrator.config.yaml`. The full
annotated schema, matching the shipped frozen dataclasses exactly:

```yaml
api_worker:
  enabled: false                    # master switch; default false
  provider: kimi-k3                 # active provider key (must exist in providers)
  max_concurrent_sessions: 1        # live api workers allowed at once
  providers:                        # registry; adding a provider is a config edit (see below)
    kimi-k3:
      base_url: https://api.moonshot.ai/anthropic   # Anthropic-compatible endpoint
      api_key_env: MOONSHOT_API_KEY                  # NAME of the env var holding the key
      model: kimi-k3                                 # pinned via ANTHROPIC_MODEL
      input_usd_per_mtok: 3.0                        # > 0 required when enabled
      output_usd_per_mtok: 15.0                      # > 0 required when enabled
      cached_input_usd_per_mtok: 0.30                # >= 0; defaults to 0.0
  budget:
    max_usd_per_session: 0          # 0 = per-session cap UNSET (calibration window)
    preflight_reserve_usd: 1.00     # headroom estimate while per-session cap is unset
    max_usd_per_day: 5.00           # daily USD ceiling
    lifetime_usd: 15.00             # lifetime USD ceiling (trial ceiling; raise post-trial)
  worker_template: worker_claude_code.md
  rework_template: rework.md
```

**Where this section lives in the layered config.** Config is loaded by
`global_config.load_layered_config`: a global layer at
`<fleet_dir>/config.yaml` (Windows: `%LOCALAPPDATA%\charlie-work\config.yaml`;
POSIX: `${XDG_STATE_HOME:-~/.local/state}/charlie-work/config.yaml`) supplies
fleet-wide defaults, and the per-repo `orchestrator.config.yaml` overrides on
any key present in both. The `api_worker` section is the **one section that is
deep-merged** (so a per-repo override of, say, `budget.max_usd_per_session` or
an added `providers` entry does not drop the global defaults). All other
sections keep shallow-merge semantics (repo keys fully replace global keys).
Put fleet-wide provider definitions and baseline caps in the global layer; put
per-repo `enabled: true` and any cap overrides in the per-repo file.

**The host environment variable.** The API key **value never lives in config** —
only the *name* of the env var does (`api_key_env`). The host running charlie
must export the env var named by the active provider's `api_key_env` (e.g.
`$env:MOONSHOT_API_KEY = "<key>"` in PowerShell). `launch_api_worker` reads it
via `os.environ.get(provider.api_key_env)`; a missing/empty var is an error
*value* (a `ClaudeWorkerRecord` with `.error` set), never a raise. The token
travels only in the child process env — it is never written to a sidecar, log,
prompt, or command argv. `doctor`'s launched-sessions probe surfaces
`provider-auth` and `budget-exceeded` failure kinds on dead sidecars.

**Where the key is stripped — and the residual exposure (issue #2795).** Because
the key value sits in the supervisor process's own environment, every
worker/reviewer *session* env is sanitized of it: `sanitize_env()` pops each
configured provider's `api_key_env` name (derived from `api_worker.providers`,
never hardcoded) for the `claude-code`, `devin-shell`, resumed-review, and
cross-family rescue launches; the api adapter keeps working because its
routing env (`ANTHROPIC_AUTH_TOKEN` et al.) is merged *after* sanitization.

The strip does **not** cover every child process the supervisor or
orchestrator spawns. A dedicated helper, `env_sanitize.strip_provider_api_keys`,
applies the same config-derived pop to any env built by copying the
supervisor's ambient environment; it runs in `sanitize_env()` and in the local
merge gate's suite launch (`orchestration.local_merge_gate` ->
`local_suite_runner.launch_suite_gate`), which executes the PR branch's
worker-authored test suite, so that child no longer inherits the key.

Runner listeners, and so every self-hosted CI job step, are covered too:
`ci_fleet_env_strip.fleet_provider_key_names` hands `ci_fleet` the configured
names from every registered repo and the global layer, and `ci_fleet` removes
them when it launches a listener (issue #2902). `CI_FLEET_ENV_STRIP=off` turns
that off.

A running listener keeps the environment it started with. After adding a
provider key to the supervisor's environment, or after the first deploy of this
strip, restart listeners with a timed drain. `charlie runners allocate` alone
leaves a running listener alone while demand holds, and starting or stopping
one by hand is a second controller:

```powershell
ci-fleet drain --start --reason manual --for 15m   # idle listeners park; busy ones finish
Get-Process Runner.Listener | Select-Object Id, StartTime, Path   # wait for the old ones to go
ci-fleet drain --clear                             # the allocator starts them again
Get-Process Runner.Listener | Select-Object Id, StartTime, Path   # later than the drain?
```

Only listeners under `runner_allocation.managed_root` count. The drain doesn't
touch any others, and a blank row is a process this user can't read.

A listener that stays busy for the whole drain never parks, so it keeps its
environment, and `ci-fleet drain --status` doesn't show listeners. If a managed
listener's start time is still older than the drain, run the drain again.

A new start time proves a restart, not a strip. The strip needs `ci-fleet`
>=0.8.3 in the process that starts the listener, and a supervisor without it logs
`no env_strip module` when it starts. That warning stays true after a sync until
the supervisor restarts.

The remaining surface, documented here as **accepted** for this repo, is:

- **Raw `run_captured` children**: `charlie_work.subprocess_runner.run_captured`
  builds its env as `{**os.environ, ...}`, so every child the supervisor or
  orchestrator spawns through it also sees the key. That includes
  `claude_code.run_quota_probe` (a real Claude CLI session launched via
  `run_captured` with a raw `os.environ`), self-deploy/pending-sync `uv sync`
  runs (whose build backends are third-party tooling), and the first-party
  git/GitHub/doctor/housekeeping commands. These children run first-party,
  reviewed command lines against in-repo targets for seconds, not minutes —
  narrower than a worker session, but still external code running under the
  supervisor's credential, so the exposure remains recorded rather than
  dismissed.

Operators who consider either surface provider key-sensitive should treat the
fleet host as holding the key in the clear (it does — the whole point of
`secretenv`'s DPAPI storage is lost the moment any child inherits it) and scope
`api_worker.enabled` / self-hosted CI accordingly.

**Validation at config load** (`ApiWorkerConfig.__post_init__`): when
`enabled: true`, `provider` must be a non-empty string naming a key in
`providers`; the active provider's `api_key_env` must be non-empty; its
`input_usd_per_mtok` and `output_usd_per_mtok` must be `> 0`; and
`cached_input_usd_per_mtok` must be `>= 0`. Budget fields must be numbers `>= 0`.
A misconfigured `api_worker` block fails fast at load — fix the config before
re-running.

### Adding a provider (config-only, no code changes)

Any Anthropic-compatible endpoint is a new entry under `providers:` — set its
`base_url`, `api_key_env`, `model`, and per-Mtok pricing, then point
`provider:` at the new key. There are **no code changes**: the registry is read
from config at load time and exposed as an immutable mapping on
`ApiWorkerConfig.providers`. To switch the active provider, change `provider:`
(and ensure the new key's `api_key_env` is exported on the host).

**Explicit non-goal:** OpenAI-protocol-only endpoints are **not** supported.
The harness is the Claude Code CLI, which speaks the Anthropic Messages API;
providers must expose an Anthropic-compatible endpoint. Revisit only when a
concretely wanted provider lacks one.

Pricing fields drive the spend ledger (see Budget operations). Per-Mtok cost is
`usd = tokens / 1_000_000 * usd_per_mtok` per token class: `input_tokens`
(including `cache_creation_input_tokens`, billed at the input rate — there is no
separate cache-write premium) at `input_usd_per_mtok`; `cache_read_input_tokens`
at `cached_input_usd_per_mtok`; `output_tokens` at `output_usd_per_mtok`. Claude
Code's self-reported dollar cost is **wrong** against non-Anthropic endpoints;
token counts are correct, so the ledger derives USD from tokens × your pricing.

### Calibration procedure (per-session cap ships UNSET)

`budget.max_usd_per_session` ships at `0.0` **on purpose** — the in-flight
enforcement code is live but dormant until you calibrate. Do not guess a cap;
measure first:

1. **Enable** the api worker (above) with `max_usd_per_session: 0`, conservative
   `max_usd_per_day` and `lifetime_usd`, and `preflight_reserve_usd` set to a
   headroom estimate (default `1.00`).
2. **Dispatch two issues with `worker.harness: api` set.** Every issue this
   pass dispatches uses the api worker — there is no per-issue routing left to
   trigger. Let both sessions run to completion.
3. **Read their ledger entries** in `.var/charlie-work/api-budget.json` under
   `sessions`. Each entry records `issue`, `session_id`, `provider`, `model`,
   `started_at`, `ended_at`, `input_tokens`, `output_tokens`, `cached_tokens`,
   `usd`, `duration_s`, and `outcome`. Inspect with:
   ```powershell
   Get-Content .var\charlie-work\api-budget.json | ConvertFrom-Json | Select-Object -ExpandProperty sessions
   ```
4. **Keep reviewing subsequent sessions** — the first two are a sample, not a
   distribution. Watch the `usd` and `duration_s` columns across several healthy
   sessions.
5. **Set `budget.max_usd_per_session`** from the observed cost distribution.
   Starting guideline: **~1.5× the max `usd` of a healthy session**. Put the
   override in the per-repo (or global) config and reload.

**Daily/lifetime caps while the per-session cap is unset.** With
`max_usd_per_session: 0`, `budget.max_usd_per_day` and `budget.lifetime_usd`
are the only caps in play — `launch_api_worker` refuses a new api launch
once either is exhausted (see Budget operations below).

### Budget operations

**Ledger location and shape.** The ledger lives at
`.var/charlie-work/api-budget.json` (`api_budget.LEDGER_FILENAME` joined to the
state dir). Shape: `days` (UTC `YYYY-MM-DD` → `{input_tokens, output_tokens,
cached_tokens, usd}` aggregate), `lifetime_usd` (running total), and `sessions`
(per-session detail list). All writes are atomic (temp-file + `replace()`), and
settlement is idempotent — re-settling the same session
(`issue` + `started_at` + `session_id`) is a no-op, so a double reap never
double-charges.

**Reading the ledger:**
```powershell
Get-Content .var\charlie-work\api-budget.json | ConvertFrom-Json
```
Today's spend is `days[<UTC date>].usd`; lifetime is `lifetime_usd`;
per-session detail is `sessions` (the calibration source).

**What happens at daily/lifetime exhaustion — launch refusal.**
`launch_api_worker` refuses a new api launch once either cap is exhausted
(`_budget_exhausted_error`, added by issue #1514 to replace the preflight
the deleted per-issue routing layer used to run). It calls
`api_budget.budget_status` against the ledger: the daily check is
`spent_today + reserve <= max_usd_per_day` (reserve is
`max_usd_per_session` when set above 0, else `preflight_reserve_usd`), and
the lifetime check is strict `ledger.lifetime_usd < budget.lifetime_usd` —
ledger spend exactly at the `budget.lifetime_usd` cap is exhausted. On
exhaustion no worker process is spawned: an `api_budget_refused` warning
event is recorded (via `instrumentation.log_event`) in `events.db`, the
SQLite audit log beside `state.json` — not in the state.json `events` ring.
Query it with
`query_events(Path('.var/charlie-work/state.json'), kind='api_budget_refused')`,
or run the one-liner from the Events section above and read the
`api_budget_refused` count (event_counts_by_kind prints counts for all kinds;
there is no kind filter). The
launch also comes back as an error record (sidecar) whose launch error
class is `budget` (`launch_events.LAUNCH_ERR_BUDGET`, "spend-cap refusal").
A missing or corrupt ledger is treated as empty spend. That lifts the lifetime
refusal only when `budget.lifetime_usd` is above `0` (empty-ledger spend `0`
compares `0 < budget.lifetime_usd`); when `budget.lifetime_usd` is `0` the
strict check is `0 < 0`, which refuses every launch — so a zero value is a
zero cap, never "unlimited" or "disabled". With an empty ledger the daily
check refuses exactly when the configured reserve (`max_usd_per_session`
when set above 0, else `preflight_reserve_usd`) exceeds `max_usd_per_day`
(so a `max_usd_per_day: 0` cap plus a positive reserve also refuses every
launch), and the check is skipped when no `config` is passed
(direct construction only — the production dispatch path always passes one).
Current and remaining headroom is surfaced by `doctor`'s api-worker probe and
the `fleet status` snapshot. See Failure modes below for the accounting and
recovery path.

**Raising caps.** Edit `budget.max_usd_per_day` and/or `budget.lifetime_usd` in
config (global or per-repo) and reload. Raising a cap lets *new* launches
through as soon as the check passes. There is no ledger reset — raising
`budget.lifetime_usd` above the ledger's `lifetime_usd` immediately restores
headroom for new launches. Raising a cap does **not**, however, clear issues already
escalated for repeated refusals under `dispatch_failed_cap_exceeded` (see
Failure modes below): re-queue those with `charlie unescalate --issue <n>`.
To start a fresh accounting period (e.g. a new billing month), the lifetime
total is the cumulative sum of all settled sessions; you raise the ceiling, you
do not zero the ledger.

**Corrupt-ledger recovery.** `api_budget.load_ledger` never raises on a
truncated or malformed `api-budget.json`. On a `JSONDecodeError`, `OSError`, or
a wrong-typed field, the file is moved aside to a timestamped sibling
`api-budget.json.corrupt-<UTC-timestamp>` (e.g.
`api-budget.json.corrupt-20260725T020000Z`) and a fresh empty ledger is used
for that run — the corrupt original is preserved on disk for forensics, and a
loud `ERROR` log line names the quarantined path. After a quarantine, the
ledger starts fresh (empty `days`/`sessions`, `lifetime_usd: 0`); GitHub labels
and `state.json` are untouched. To recover: find the quarantined file
(`Get-ChildItem .var\charlie-work\api-budget.json.corrupt-*`), extract any
forensic value, and move it aside — do not delete it silently. Corruption is
almost always a process kill mid-write; the atomic temp-file-then-`replace`
write makes a torn final file rare, but does not protect a manually edited file.

### Failure modes

Three api-specific failure outcomes. The first two are surfaced as values on
the sidecar (`failure_kind` field of `issue-<n>.api.json`) and never raised;
the third is a launch refusal before any worker process exists:

**`budget_exceeded` (in-flight per-session cap).** When
`budget.max_usd_per_session` is set (`> 0`), each supervision pass accumulates
token usage from the live session's `events.jsonl` and computes USD via
`api_budget.cost_usd` with the active provider's pricing
(`worker._api_session_over_budget`). If cost exceeds the cap, the process tree
is killed via the shared `kill_process_tree` helper (orphan processes swept
too), the sidecar is marked `failure_kind: "budget_exceeded"` via an atomic
write, and a `session_budget_exceeded` event is appended to `state.json`. The
killed session then flows through the **existing** dead-worker reconciliation
on the next pass: with-PR → review/rework; without-PR → re-dispatched using
the pass's configured worker harness — unconditionally api again if
`worker.harness: api` is still set, since Phase 2 removed the per-issue
fallback that used to try a different harness here. When the cap is `0`/unset
the check is entirely dormant (no cost
computation beyond what settlement already does). Non-api workers are never
budget-evaluated.

**`provider_auth` (dead/invalid API key).** When an api session exits, its log
tail is matched against 401/403/authentication/invalid-api-key patterns
(`throttle_signatures._PROVIDER_AUTH_PATTERN`, api-kind only, checked **before** generic
throttle markers so a dead key is never mislabeled as a throttle). On a match,
`failure_kind` is set to `provider_auth` and the provider enters a cooldown
reusing the existing `throttled_until` state mechanism
(`state.set_throttled_until`) with the quota-exhaustion constant — **24 hours**,
not the 15-minute rate-limit window, because a dead key will not self-heal.
While `throttled_until` is in the future, the dispatch-level throttle gate
(`is_throttled(state)`, checked at the top of both first-pass and rework
dispatch) defers the **entire** pass — Phase 2 removed the per-issue routing
layer that used to fall just the affected issue back to a different adapter,
so a cooldown now pauses dispatch fleet-wide rather than routing around
itself. Recovery:

1. **Check the key env var** named by the active provider's `api_key_env` is
   present and valid on the host (e.g. `$env:MOONSHOT_API_KEY` is set and the
   key is not expired/revoked).
2. Then either **let the 24h cooldown lapse** (`is_throttled` returns false once
   `now >= throttled_until`) or **clear the throttle state** by setting
   `throttled_until` to `null` in `.var/charlie-work/state.json` (atomic write —
   never edit in place while a pass is running).

**`budget` launch refusal (daily/lifetime cap exhausted).** Before any
process spawns, `launch_api_worker` refuses the launch when
`api_budget.budget_status` reports the daily or lifetime cap exhausted (see
Budget operations above for the exact checks). The launch returns an error
record — the sidecar `issue-<n>.api.json` with `.error` set — with launch
error class `budget` (`launch_events.LAUNCH_ERR_BUDGET`), and an
`api_budget_refused` warning event is recorded (via
`instrumentation.log_event`) in `events.db` — query it with
`query_events(Path('.var/charlie-work/state.json'), kind='api_budget_refused')`.
Recovery depends on which cap is exhausted. (A missing or corrupt ledger makes
`budget_status` report empty spend. That lifts the lifetime refusal only when
`budget.lifetime_usd` is above `0`; with `budget.lifetime_usd: 0` the strict
check is `0 < 0`, which refuses every launch. The daily check fails on an
empty ledger exactly when the configured reserve exceeds `max_usd_per_day`.)

- **Daily cap exhaustion: the refusal itself lifts at the UTC date
  rollover.** The daily check reads `ledger.days[<UTC date today>]`, so once
  the clock ticks into a new UTC date the ledger shows no spend for "today"
  and launches are allowed again. To lift it sooner, raise
  `budget.max_usd_per_day` in config (global or per-repo) and reload.
- **Lifetime cap exhaustion does not self-clear.** Lifetime spend never
  decays; the only recovery is raising `budget.lifetime_usd` in config
  (global or per-repo) and reloading. There is no ledger reset (see
  "Raising caps" above).

**What lifting the cap does and does not do.** For a *fresh first-pass*
dispatch, each refusal is accounted as a launch failure: the refused launch
carries `failure_kind: None` (the refusal records only the `budget` launch
error class), so it flows through the generic dispatch-failure path
(`orchestration/dispatch_state.py`, the `dispatch_failed` branch) and every
refusal appends one timestamp to the issue entry's `dispatch_failed_at` list.
Within `watchdog.redispatch_window_minutes` (default 240), once more than
`watchdog.max_auto_redispatch` (default 3) refusals have accumulated, the
issue escalates with reason `dispatch_failed_cap_exceeded`
(`reason_class: mechanical` — see
`orchestration/state_mechanical.py`). Escalations with this reason are never
auto-cleared: the mechanical de-escalation sweep skips them (`no_open_pr` —
the launch never produced a PR). Lifting the cap (UTC rollover for the daily
cap, or raising `max_usd_per_day`/`lifetime_usd`) restores headroom for
*future* launches only; an issue already escalated this way stays escalated
until you re-queue it explicitly with `charlie unescalate --issue <n>` —
which also resets the issue's `dispatch_failed_at` window (add `--requeue`
if the issue's own branch already carries a diff against the base and you
want a fresh worker anyway), so the next refusal starts a fresh count. The
sub-bullets above therefore describe only when new launches stop being
refused — recovering an issue already escalated under
`dispatch_failed_cap_exceeded` requires this operator action.

`doctor` surfaces both failure kinds: its launched-sessions probe appends
`provider-auth: <issues>` and `budget-exceeded: <issues>` fragments to the
session-record summary when any dead sidecar carries those kinds.

## Cloud workers (`claude-cloud`)

`claude-cloud` runs a worker as a Claude Code cloud session on the operator's
subscription, so the fleet host carries only a waiting process for it. For the
design and its measurements see
[design/2026-12-11-cloud-execution.md](design/2026-12-11-cloud-execution.md);
for the flow and the `cloud:` config section see
[WORKFLOWS.md](WORKFLOWS.md#e-claude-cloud-worker-harness).

The process the fleet launches is a **watcher**
(`python -m charlie_work.cloud_session.watch`), not the worker. It publishes the
prompt on a prompt branch, fires the repo's cloud task with that branch's name,
polls for the work branch and an outcome branch, fast-forwards the local
worktree, writes `.worker-outcome.json`, removes both branches and exits. To
the rest of the fleet it is an ordinary worker with a pid, a log, a worktree and
an outcome file, so the stall sweep, PR creation, rework and the role chain
apply unchanged.

### Files and where to find a session

All of these live in the launched-session directory
(`<state dir>/dispatches/sessions/`, unless `devin.sessions_dir` overrides it):

| File | Holds |
|---|---|
| `issue-<n>.claude.log` | the watcher's log (`issue-<n>-rework.claude.log` for a rework run) |
| `issue-<n>.cloud.json` | the worker sidecar, plus `release_argv`, the command that stops the session if the watcher dies |
| `issue-<n>.cloud-state.json` | the session's id and URL, its attempt number, its two branch names and whether it is `finished` |
| `issue-<n>.cloud-release.log` | the log of the detached release process (see "A dead watcher" below) |

The session URL is `url` in `issue-<n>.cloud-state.json` and is also in the
first lines of the watcher log: `cloud: session <id> started <url>`. Open it to
read the session's transcript.

### Log markers and exit codes

A failed run ends with a non-zero exit code and, as a rule, one marker line.
Exit `0` means the outcome was delivered to the worktree. Two cases break the
rule: argparse exits `2` on a usage error with no marker, and when the session
record cannot be written at the end of a run, `CLOUD_WATCHER_ERROR` is logged
beside the outcome's own exit code (`0`, `4`, `5` or `6`) instead of replacing
it. A started watcher's first line is `CLOUD_WATCHER_START`, which is not a
failure marker; release mode does not log it.

| Marker | Exit | Meaning |
|---|---|---|
| `CLOUD_UNAVAILABLE: <reason>` | 3 or 5 | The cloud side could not be reached or prepared: the fire was refused or returned no session id (3; the fire response is echoed in the lines before the marker), or the earlier attempt's session could not be stopped and may still be running, or the repo is public (or its visibility unreadable) and `cloud.allow_public_repo` is off (3; nothing is published or started), or the worker's branch or the prompt branch could not be published because origin was unreachable or the push could not run, or a stale outcome branch was not cleared (5). It is always the last line of the log. |
| `CLOUD_BRANCH_REJECTED: could not publish <branch>` | 5 | origin refused the push of the worker's branch (a non-fast-forward, or branch protection). Not an outage: no fallback is selected for it. An unreachable origin at that step is `CLOUD_UNAVAILABLE` instead. |
| `CLOUD_OUTCOME_INVALID: <problem>` | 4 or 5 | The outcome branch held no usable `worker-outcome.json`, or its `head_sha` never matched the work branch, or the worktree's fast-forward never landed on that head, within the settle window (4); or the worktree could not be fast-forwarded to the work branch (5). |
| `CLOUD_SESSION_TIMEOUT: no outcome after <n> minutes` | 6 | `cloud.max_session_minutes` passed with no outcome. The watcher sent the stop message; `stop delivered=` says whether it arrived. When it did not, the record stays unfinished and only the prompt branch is removed: a later release removes the outcome branch after it delivers the stop. |
| `CLOUD_WATCHER_ERROR: <detail>` | 7, or 0, 4, 5 or 6 | Exit 7 is the watcher's own unexpected error on the host: an unreadable prompt, an unwritable outcome file, or any other exception (a traceback follows it). When a session was already running unrecorded, the line says whether its stop was delivered. The marker also appears beside the outcome's own exit code (0, 4, 5 or 6) when only the finished-record write failed. |
| `CLOUD_STOP_UNDELIVERED: session <id> may still be running` | 8 | Release mode only: the stop message did not arrive, so the record stays unfinished and the next attempt's watcher tries again before it starts. A watcher that cannot stop its predecessor logs the same marker and, while that session is younger than `cloud.max_session_minutes` plus one poll interval, refuses to start (`CLOUD_UNAVAILABLE`, exit 3, the record untouched); past that it logs the session as abandoned, removes its branches and starts. |

### When the cloud is unavailable

A failed start logs `CLOUD_UNAVAILABLE` last in the log, and a log with no
`CLOUD_WATCHER_START` line (a launch prefix that failed, a watcher that could not
import) counts the same. The failure classifier (claude-cloud logs only; the
marker is line-anchored, the banner is looked for in the whole log) maps either
to `cloud_unavailable`, unless the end of the log also names a provider limit,
which wins. That kind is in the quota ledger's restricting set and in the
provider-throttle set, so it consumes no redispatch or rework cap: the next entry
of the worker's role chain is used (`role_fallback_selected` records it), and a
repo whose chain is only `claude-cloud` waits and retries.

The restriction belongs to the cloud task (`cloud.trigger_id`), not to the
harness: a repo with another task keeps launching on `claude-cloud`, and repos
that share a task share the restriction. It lasts 30 minutes, then doubles for
each consecutive failure after it expires, up to 4 hours, and resets after two
quiet hours.

### Stopping a session by hand

Prefer ending the watcher: the fleet reaps a dead watcher and starts the release
below, which stops the session and removes both branches. When the watcher is
already gone and no release ran, send the stop message yourself, with neither
`ANTHROPIC_API_KEY` nor `ANTHROPIC_AUTH_TOKEN` set so the CLI uses the
subscription login:

```
claude -p "FLEET-STOP: stop working now and push nothing further." --cloud <session id> --output-format json
```

The text is `bootstrap.STOP_TEXT`, which the protocol tells a session to obey.
Then delete any `fleet-prompt/issue-<n>-a<k>` and `fleet-outcome/issue-<n>-a<k>`
branch left on origin.

### A dead watcher

A watcher that is killed (a stall reap, a daemon stop, a host reboot) leaves its
session running. When the fleet reaps it and the session record is unfinished,
it starts a detached `watch --release-only` process from the sidecar's
`release_argv`, pinned with `--expect-session` and `--expect-attempt`, logs to
`issue-<n>.cloud-release.log` and emits `cloud_session_release_started`. The
process sends the stop message, removes both branches (only the prompt branch
while the stop is undelivered) and marks the record finished. The command names the fire token's variable (`--fire-token-env`, never
its value), and neither the environment the reap gives the process nor the
process's own children hold that variable. If a newer attempt already replaced the session it leaves it alone and
exits `0`; if it could not deliver the stop it exits `8` and the record stays
open. The next attempt's watcher repeats the release before it starts, and does
not start while the stop is still undelivered and the session is younger than
`cloud.max_session_minutes` plus one poll interval.

### Kill switch and caps

- **Kill switch:** `cloud.enabled: false`. For a remote harness this is a cap of
  `0`, so launches move to the next role-chain entry; it also holds when
  `fleet.max_concurrent_sessions_by_harness` names the harness. It does not end
  a watcher that is already running.
- **No task, no cloud:** an empty `cloud.trigger_id`, or an empty
  `cloud.fire_token_env`, is the same cap of `0`. The harness ships on, so a repo
  that has not set up a task and its token variable simply never launches on it.
- **Cap:** the harness's entry in `fleet.max_concurrent_sessions_by_harness`,
  else `cloud.max_concurrent_sessions`. Cloud sessions do not count against the
  host-wide session cap; a repo's own `dispatch.max_concurrent_sessions` still
  counts them.
- **Fire caps (documented by the vendor, not tested here):** 30 fires an hour
  per task, shared with manual runs, and 100 API fires an hour per account. The
  endpoint is labelled experimental.

### Setting up a repo

Once per repo, by the operator. Cloud workers are for private repos: the prompt
branch puts the worker prompt on `origin`, where anyone can read it in a public
repo, so a public repo needs the operator's approval before it gets a task. The
approval is `cloud.allow_public_repo: true`: without it the watcher checks the
repo's visibility before it publishes anything and refuses a public repo, or one
whose visibility is not known, with `CLOUD_UNAVAILABLE`. The launcher reads the
visibility with the fleet's own `gh` login and passes it to the watcher
(`--repo-visibility`), because the watcher runs in a worker environment, which
has no `gh` login. A watcher started by hand without the argument looks it up
itself.

1. On claude.ai, create a cloud scheduled task for the repo. Give it no
   schedule (it only ever fires through the API; disabled or not, it still
   fires), a Sonnet model (a cloud worker never runs an Opus model), and
   **clear its connectors**: a new task gets the account's attached.
2. Set its stored prompt to `bootstrap.TASK_PROMPT`, verbatim.
3. Generate the task's API token. It is shown once, and **generating a new one
   revokes the old one**, as does deleting the task. Put it in the host's secret
   store under a name such as `CLOUD_FIRE_TOKEN_<REPO>`; never in config, a log
   or a command line.
4. In that repo's own config layer (not this repo's), set the three per-repo
   fields:

   ```yaml
   cloud:
     trigger_id: trig_XXXX
     fire_token_env: CLOUD_FIRE_TOKEN_<REPO>
     launch_prefix: ["<secret store>", "run", "CLOUD_FIRE_TOKEN_<REPO>", "--"]
   ```

   `launch_prefix` puts the token in the watcher's environment alone; the
   daemon's environment never holds it. With an empty `launch_prefix` the token
   would have to be in the daemon's environment, and every local worker the
   daemon starts would inherit it, so `claude-cloud` stays disabled (cap 0)
   until a `launch_prefix` is set; the doctor reports that as an error. The variable must not be
   `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`; config refuses both, in any
   case.
5. Put `claude-cloud` in the repo's worker chain, keeping local harnesses as its
   fallbacks.
6. Run `charlie doctor --adapter-probe`. The cloud checks run only under that
   flag, and only when `claude-cloud` is in `worker.harness` or a
   `worker.fallbacks` entry:

   | Check | Reports |
   |---|---|
   | `claude cloud CLI probe` | fails when `claude --version` (the `cloud.command` form, run without the billing variables) does not run |
   | `claude cloud billing` | fails when a billing variable (any case) is in the daemon's environment |
   | `claude cloud task` | fails when `cloud.fire_token_env` is empty, or the variable does not reach a process started through `cloud.launch_prefix`; an empty `cloud.trigger_id` is a warning, the valid "not set up" state |
   | `claude cloud repo visibility` | fails when the repo is public and `cloud.allow_public_repo` is off; warns when `gh repo view` cannot say; checked only when `cloud.trigger_id` is set |
   | `claude cloud token exposure` | fails when `cloud.fire_token_env` is set and `cloud.launch_prefix` is empty: claude-cloud is disabled until a prefix supplies the token |

   The task check starts a Python no-op through the prefix and reads only its
   exit code. It never prints, logs or fires the token, because a real fire
   would start a session.

### Signals to act on

The doctor's cloud checks run only under `charlie doctor --adapter-probe`.

| Signal | Meaning | Action |
|---|---|---|
| `CLOUD_UNAVAILABLE` on every launch | the token was regenerated or the task deleted (401/404), the fire cap was hit (429), or the endpoint changed (it is labelled experimental) | run `charlie doctor --adapter-probe`; read the fire response in the watcher log; regenerate and re-store the token, or recreate the task and update `cloud.trigger_id` |
| `CLOUD_OUTCOME_INVALID` more than once in ten sessions | sessions are not following the protocol | read one session's transcript at its URL; tighten `bootstrap._PROTOCOL` |
| `fleet-prompt/*` or `fleet-outcome/*` branches older than a day | a watcher died without being reaped | `charlie doctor --adapter-probe`; delete the branches; check the reap path |

Also watch `CLOUD_SESSION_TIMEOUT`: a cluster of them can mean a usage limit hit
inside the session, which holds a cloud slot for `cloud.max_session_minutes`.

## Needs-attention notification and detection latency

charlie-work has no daemon — detection is strictly invocation-cadence-bound. A stalled session found on pass N is invisible until pass N+1 runs, and nothing runs it automatically unless you schedule it. The pluggable `notify` layer (configured under `notify:` in `orchestrator.config.yaml`) turns health transitions (STALLED / RUNAWAY / DEAD / escalated-to-human) into outbound signals an operator actually sees — webhook, desktop toast, shell command, or file.

**Detection latency = invocation cadence.** There is no background daemon; this design does not add one. If you run `charlie bash-rats` (or `charlie fleet bash-rats` for multi-repo) manually every hour, a stalled session can go undetected for up to an hour. For timely detection, schedule periodic invocation:

- **cron (Linux/macOS)**: See `examples/schedule/charlie-fleet.cron` for a commented crontab entry. Adjust the interval (e.g., `*/5 * * * *` for every 5 minutes) based on how quickly you need to detect issues.
- **Windows Task Scheduler**: See `examples/schedule/charlie-fleet-task.xml` for an XML template. Import with `schtasks /create /xml charlie-fleet-task.xml /tn "charlie-work fleet"` and adjust the `<Interval>` (e.g., `PT5M` for 5 minutes).

The `notify` layer is disabled by default (`notify.enabled: false`). To enable it, add a `notify:` section to your `orchestrator.config.yaml` — see `examples/notify.config.yaml` for sink options (webhook, desktop, shell, file). The layer emits a digest once per pass if any issue's health state changed since the last pass, comparing against a dedicated per-issue `health` field in `state.json` (not the capped `events` log). Sink failures never fail the pass — errors are returned as values and logged.

## Foremen

A **foreman** is a chartered outcome manager above the fleet (ADR-0010,
`docs/design/2026-11-25-foreman-layer-design.md`): you write an outcome once
as a charter, and the foreman files and arms the issues that deliver it,
watches them through the lifecycle, and raises items for you. The fleet
supervise loop runs `charlie scheme` (one foreman pass) as a child process
every `foreman.pass_interval_minutes` (default 5) — there is nothing to
schedule and no long-lived model process. Foremen live under
`<fleet_dir>/foremen/<name>/`.

### Create

```powershell
charlie gang new the-gang-migrates-the-transport --from examples/foremen/migration
```

`new` copies `charter.yaml` and `instructions.md` from `--from` (or writes a
minimal pair without it) and leaves the foreman **paused** — nothing runs
until you say so. Before resuming, edit the charter: `name` must equal the
directory name you scaffolded under, `repos` names exactly one fleet
registry key, and `done_when.check` is the argv that proves the outcome —
it runs in a fresh detached worktree at the default branch tip, and exit 0
moves the foreman to `done` and raises a final report item. Guidance shared
across foremen (issue style, planning rules) lives in
`foremen/_shared/*.md` — `instructions.md` includes one by stem as
`$section_<stem>`; copy `examples/foremen/_shared/` beside your foreman if
you want the shipped set. `charlie gang list` and `charlie gang show <name>`
inspect state, bounds usage, and open items.

### Probation: three dry Turns while paused

`--dry-run --only <name>` is the one pass mode a paused foreman answers: it
runs Collect and Decide and prints what Apply would do, with zero effect.

```powershell
charlie scheme --dry-run --no-decide --only <name>   # briefing only; launches no model, costs nothing
charlie scheme --dry-run --only <name>               # launches Decide; prints the Apply plan
```

Run it three times. Go live only when every `file_issue` action passed the
lint and no action was refused on authority — `charlie gang pepe-silvia
<name>` prints the briefing behind any dry Turn. A dry Turn that reports
denied tool calls (the `permission_denials` line under the plan) is not a
valid probation Turn — the model could not read the tree it planned
against. A dry Turn that fails is reported (pass outcome plus a
`foreman_turn_failed` event) but does not count toward the fault limit. A fleet-wide `--dry-run`
(no `--only`) previews the pass exactly: paused foremen skip, the way a
live pass skips them. When a Turn fails at Decide the returned error is
only the tail — the full command line is in the Turn's `decide.log`.

### Live, and the operator's half

```powershell
charlie gang resume <name>                          # paused/faulted → active
charlie gang interventions [<name>]                 # open items: question, options, the command that enacts each
charlie gang intervene <name> <item> --choose 0     # answer an item (index or exact option text)
charlie gang snooze <name> <item> --until <local time>   # hide it; charlie gang dismiss <name> <item> closes it
charlie gang dayman [<name>]                        # the newest report item
charlie gang pause <name>                           # stops Turns that have not happened yet
charlie gang say <name> "prefer one PR per module"  # an instruction into its inbox
charlie gang signal <name> --source ci --file evt.json     # external data in, never an instruction
```

An item never expires and never answers itself: a decision item unanswered
for `bounds.max_unanswered_days` moves the foreman to `degraded` — it keeps
planning but new issues stay unarmed — until you answer. Pausing, `faulted`
and `done` stop Turns and nothing else; issues already armed are ordinary
fleet issues and keep flowing.

### Recover from `faulted`

Three consecutive failed Turns (launch error, schema-invalid output, Apply
exception) move a foreman to `faulted` and raise a report item carrying the
resume command. Read the item with `charlie gang interventions <name>` and
the `foreman_turn_failed` events in the foreman's `events.db` for the stage
and error, fix the cause, then `charlie gang resume <name>` — it clears the
failure count and makes the foreman active again. A `done` foreman is
finished: `done_when.check` passed, the final report item shows under
`charlie gang dayman`, and no further Turns run.
