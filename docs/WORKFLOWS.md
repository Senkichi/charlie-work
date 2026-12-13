# Workflows

End-to-end operator loops with exact CLI commands. For what each command
does internally, see [ARCHITECTURE.md](ARCHITECTURE.md); for recovery
procedures, see [RUNBOOK.md](RUNBOOK.md).

All commands below assume you're in the consumer repo root with
`orchestrator.config.yaml` present (or accept the dataclass defaults) and
`charlie` resolved via `uv run charlie ...` (or a bare `charlie` if
the venv is activated). Add `--json` for machine-readable output and
`--dry-run` to suppress mutating `gh` calls, the fleet self-deploy FF-pull and
`uv sync`, and the runner scale-event and pool-sample writes. It does **not**
suppress local state writes in general or worker adapter subprocesses (see the
scope caveat in
[QUICKSTART.md](QUICKSTART.md#5-first-cycle-intake--dispatch--review--merge)).

## (a) Devin manual adapter loop

The operator-confirmed default (`worker.harness: manual` — either shipped
example profile). No subprocess launches a worker; you paste the rendered
prompt into a Devin session by hand.

```powershell
# 1. Preflight once per session
charlie doctor

# 2. See what's ready
charlie roll-call --json

# 3. Write worker prompts + issue snapshots for every automated-ready issue
charlie intake

# 4. Select and "dispatch" a wave — writes session-manifest.json and
#    worker-prompt.md per issue, labels agent:queued (manual adapter
#    never promotes straight to agent:in-progress — see
#    ARCHITECTURE.md#invariants)
charlie work --limit 3

# 5. Open .var/charlie-work/dispatches/session-manifest.json.
#    For each session listed, open a Devin session and paste in the
#    contents of that issue's worker-prompt.md
#    (.var/charlie-work/issues/issue-<n>/worker-prompt.md).

# 6. ...worker works, opens a PR referencing the issue...

# 7. Generate the adversarial review packet
charlie why-charlie-hate --pr 123

# 8. Read .var/charlie-work/prs/pr-123/review-prompt.md, do the adversarial
#    review yourself (or via an orchestrating Claude session using
#    prompts/orchestrator.md as its operating brief), write a summary,
#    then record the decision
charlie verdict --pr 123 --decision approved --summary-file review.md
#    or:
charlie verdict --pr 123 --decision request_changes --summary-file review.md --comment
charlie verdict --pr 123 --decision blocked --summary-file review.md

# 9. Merge once approved and required checks are green
charlie ship-it --pr 123
```

Dispatch is dependency-aware by default (issues with open blockers are held
back; the rest go most-unblocking-first, `dispatch.order` — default `oldest` —
breaking ties). To pin an explicit order or subset instead:

```powershell
charlie work --issues 565,570,572
```

Numbers that aren't currently dispatchable (already active, terminal, or
missing the `ready` label) are silently skipped — check the returned
`selected_count` vs. `attempted_count` in `--json` output to confirm what
actually went through.

To run intake + dispatch + review + conditional-merge in one pass (steps
3, 4, 7-9 collapsed, looping over every open linked PR):

```powershell
charlie bash-rats --limit 3
```

## (b) Devin shell adapter loop

Set `worker.harness: devin-shell` (as in
`examples/orchestrator.config.devin.yaml`). Non-blocking, headless:
`launch_devin_session()` spawns `devin --prompt-file <path> --print` via
`Popen` and returns immediately, writing a sidecar JSON
(`sessions_dir/issue-<n>.json`) so the orchestrator can find it again without
blocking on the worker.

```powershell
# 1. Preflight, confirm the devin CLI itself is reachable. --adapter-probe
#    runs devin_shell.probe_devin() and surfaces stale/failed sessions.
charlie doctor --adapter-probe

# 2-3. Same as the manual loop: status, intake
charlie roll-call --json
charlie intake

# 4. Dispatch launches a `devin --print` process per selected issue (instead
#    of only writing a manifest) and labels agent:in-progress immediately —
#    a real worker was launched, not just a manifest written
charlie work --limit 3

# 5. Poll for liveness/completion instead of pasting anything by hand.
#    `charlie doctor --adapter-probe` reports failed/exited sessions, or
#    read the sidecars directly:
python -c "from pathlib import Path; from charlie_work.devin_shell import read_session_records; from charlie_work.worker_fate import is_alive; recs = read_session_records(Path('.var/charlie-work/dispatches/sessions')); [print(r.issue_number, is_alive(r.pid, r.process_start_time)) for r in recs]"

# 6-9. Same why-charlie-hate/verdict/ship-it sequence as the manual loop
charlie why-charlie-hate --pr 123
charlie verdict --pr 123 --decision approved --summary-file review.md
charlie ship-it --pr 123
```

Respect the documented single-threaded SQLite-contention ceiling on the
Devin CLI's own session store — do not dispatch large parallel waves against
this adapter (see
[RUNBOOK.md](RUNBOOK.md#session-limit--quota-discipline)).

## (c) Claude Code worktree adapter loop

Set `worker.harness: claude-code` (as in
`examples/orchestrator.config.claude-code.yaml`).
Each worker gets an isolated git worktree (via `worktree.create_worktree()`,
junction-linked to a shared `.venv` when `venv_source` is given) and a
headless `claude -p --permission-mode acceptEdits` process launched inside
it — promoting an emergent manual pattern (human hand-assembles a
worktree + pastes a prompt into an interactive `claude` session) into code.
The worktree checkout itself carries the repo's tracked `.claude/settings.json`
permissions/hooks for free — no separate config plumbing needed for that.

```powershell
# 1. Preflight — with claude-code.yaml as your config, worker_template is
#    already worker_claude_code.md. --adapter-probe runs claude_code.probe_claude().
Copy-Item ..\charlie-work\examples\orchestrator.config.claude-code.yaml orchestrator.config.yaml
charlie doctor --adapter-probe

# 2-3. status, intake — identical to the other two loops
charlie roll-call --json
charlie intake

# 4. Dispatch creates one worktree + one headless claude -p process per
#    selected issue, writes an issue-<n>.claude.json sidecar, and labels
#    agent:in-progress on a confirmed launch
charlie work --limit 3

# 5. Worker runs inside its own worktree, opens a PR referencing the issue,
#    the orchestrator's dispatch loop or a periodic status check picks up
#    completion via the PR appearing on GitHub. `charlie roll-call` now
#    includes a `workers` health section (classify_worker_health over each
#    live sidecar) so you can see STALLED / RUNAWAY / DEAD workers per pass.

# 6-8. Same why-charlie-hate/verdict/ship-it sequence
charlie why-charlie-hate --pr 123
charlie verdict --pr 123 --decision approved --summary-file review.md
charlie ship-it --pr 123
```

**Worktree cleanup after the PR merges or is abandoned** must go through
`worktree.remove_worktree()` (or its exact manual teardown order) — never a
bare `git worktree remove --force` or `rm -rf` if a `.venv` junction is
present. See
[RUNBOOK.md](RUNBOOK.md#worktree-cleanup-gone-wrong-junction-hazard) for the
full hazard writeup and manual recovery steps.

## (d) opencode worker harness

`worker.harness: opencode` -- or, more usefully, an `opencode` entry in
`worker.fallbacks` -- launches a headless `opencode run` session through the
same worktree/sidecar/terminal-watcher stack as a claude-code worker
(`opencode_worker.launch_opencode_worker`; sidecar `issue-<n>.opencode.json`).
Review-capable since 2026-11-16: an `opencode` entry in
`reviewer.fallbacks` (or `reviewer.harness: opencode` itself) launches a
reviewer through the same detached-HEAD review checkout as claude-code. The
review template always carries `--standalone` (a private server per session),
and `sanitize_review_command_template` ADDS it when an operator
`opencode.command` override omits it and strips `--server`: without a private
server `run` connects to the operator's shared background service, whose own
env would bypass the per-issue data dir, the deny policy and the seeded
credential (verified against the installed 2.3.0 binary). The
read-only posture is enforced in env, not argv — the launcher injects
`OPENCODE_CONFIG_CONTENT` with a deny-default permission policy
(`opencode_review_policy._REVIEWER_CONFIG`: read/grep/glob/list tools plus a
prefix allowlist of read-only git/gh verbs), and `--agent` (plus the 2.x
session/server movers `--continue`/`--session`/`--worktree`/`--fork`/
`--server`) are stripped from the template so no argv token can move the
permission, checkout or server boundary. `resolved_review_effort` is folded
into the model pin as `provider/model#variant` (opencode 2.x has no
`--variant` flag; verified against the installed 2.3.0 binary); `--max-turns`
has no equivalent and is not pinned.

The reviewer is read-only in a narrow, explicit sense: no `edit`/`write`, no
`webfetch`/`websearch`, no shell verb outside the read-only git/gh allowlist,
and **no test runner**. Test execution is deliberately excluded even though
the shared review prompt permits one targeted run: the checkout is the PR's
code, so a test run imports the PR's `conftest.py` — turning prompt-injected
PR text into arbitrary code execution. That is the worker's and CI's job
(parity with the devin-shell reviewer, whose prompt forbids tests). Host
`read`/`external_directory` stay allowed because the packet path is per-PR
dynamic; the guarantee is that no allowed tool can *carry data off-host* and
none can *execute PR code*, not that the reviewer cannot read a host file.

One consequence, reported by `charlie doctor` (opencode review provider
visibility) as a warning: a review launch pins `OPENCODE_CONFIG_DIR` to a
per-issue empty directory, because the operator's global config is the
agent-permission override vector the deny policy closes. A reviewer
therefore sees only the providers/models built into the binary — a reviewer
model whose provider is custom (declared only in
`~/.config/opencode/opencode.json`) fails at launch with `provider.no-route`,
and a host override of a built-in provider simply does not apply to reviewers.

```yaml
worker:
  harness: devin-shell
  model: swe-2-high
  fallbacks:
    - {harness: devin-shell, model: gemini-3-8-flash-high}
    - {harness: opencode, model: glm-5.3-flash}   # OpenCode Go subscription

opencode:            # all optional
  provider: opencode-go   # prefixed onto a bare model -> opencode-go/glm-5.3-flash
  variant: ""             # reasoning-effort variant, folded into the model
                          # pin as provider/model#variant (low|high|max)
  release_blocked_tool: true   # kill switch for the stalled-lane release below
  worker_env: {}          # merged last; operator values win
```

What the launcher pins, and why:

- `opencode run --auto --format json --model <provider>/<model>`, prompt on
  stdin. `--auto` matters: without it `run` auto-*rejects* permission requests
  (e.g. `external_directory`) instead of prompting. An empty model is refused
  as a launch error rather than falling back to opencode's last-used model.
- `OPENCODE_CONFIG_CONTENT` allows every tool (parity with the claude-code
  worker's `bypassPermissions`) and turns off autoupdate, sharing and
  snapshots.
- A per-worker `XDG_DATA_HOME` (`<sessions_dir>/opencode-data/issue-<n>`):
  concurrent runs sharing one `opencode.db` die at startup with `database is
  locked`. The host `opencode auth login` credentials are forwarded in memory
  via `OPENCODE_AUTH_CONTENT` (child env only -- never a sidecar, log or argv).
- `OPENCODE_DISABLE_CLAUDE_CODE_PROMPT=1`: opencode otherwise injects the
  operator's personal `~/.claude/CLAUDE.md` into the worker. The repo's own
  `CLAUDE.md`/`AGENTS.md` and `.claude/skills` still load.
- `OPENCODE_EXPERIMENTAL_BASH_DEFAULT_TIMEOUT_MS=1800000`: the default 2-minute
  bash-tool timeout kills a full local test run.

**Usage-limit cooldowns.** OpenCode Go meters a rolling 5-hour, a weekly and a
monthly budget, and opencode logs only "Usage limit reached" -- never which one
tripped or when it resets. When an opencode death classifies `quota_exhausted`,
`opencode_limits.go_quota_reset` (`AdapterFateProfile.quota_reset`) probes the
Go API once (`GET /models`, then a 1-token chat request with the host
credential): a `GoUsageLimitError` 429 gives the real reset (`retry-after`, else
the `limitName` window), so the ledger restricts the entry until exactly then; a
200 means the limit already reset (15-minute cooldown). No credential, a
network error or any other answer keeps the fixed 24h. One probe per 2 minutes
per process.

**Silent stalls on an orphaned pipe holder (#2794).** An opencode `bash` tool
call does not complete until its stdout/stderr pipe reaches EOF. A command that
backgrounds a process (`server &`, an orphaned test-runner worker) hands that
process the pipe's write end and outlives its shell; the tool's own timeout kills
only the shell, so the call -- and with it the whole `opencode run` -- blocks with
no event, no provider error, a frozen worktree mtime and a live pid. The worker
then looked like any other stall and was reaped at `stall_minutes` with
`failure_kind: null`, discarding a session that was one pipe close from finishing.
The holder is not a descendant of the worker (the shell exited; Windows never
reparents), so it is found by what it shares with the worker instead: a cwd inside
the worker's own worktree, a start after the worker's, and an orphaned parentage
(the recorded parent is missing, or its pid was recycled onto a younger process --
a process with a live parent is never selected). The cwd rule is new kill reach:
`sweep_orphan_processes` matches the worktree path in the CommandLine, not the
cwd, so the release can end an orphan that sweep would not (for example a helper
the worker detached from its launcher); it runs once per dispatch, only for a
worker already past `stall_minutes`. A dry-run pass never asks for a release and
previews the ordinary reap. When the stalled-session lane sees a STALLED opencode
worker, and the rate-limit defer does not explain the silence, it kills those holders once
(`pipe_holder_release.release_pipe_holders`, event `session_tool_released`) and
leaves the worker running; the blocked call then returns and the model carries on.
The release is one-shot per dispatch (`tool_released_at` on the sidecar): a worker
still STALLED `RELEASE_RESUME_GRACE` (10 minutes) later, or one with no holder to
release, takes the ordinary reap. The primitive refuses unless it can anchor on the
worker -- the recorded pid must still carry the recorded start time, and its own cwd
must be inside the worktree -- so a recycled pid or a wrong worktree path kills
nothing. `opencode.release_blocked_tool: false` restores the outright reap. The
stall boundary itself is unchanged; what changes is that the session survives it.

`charlie doctor --adapter-probe` probes the opencode binary whenever opencode is
the primary *or* any fallback entry, so a missing binary surfaces before a
failover needs it.

## (e) claude-cloud worker harness

`worker.harness: claude-cloud` -- or, more usefully, a `claude-cloud` entry in
`worker.fallbacks` or at the head of the chain -- runs a worker as a Claude Code
cloud session on the operator's subscription
(`cloud_worker.launch_cloud_worker`; sidecar `issue-<n>.cloud.json`). It is
worker-only: `reviewer.harness` and `reviewer.fallbacks` refuse it. The chain
entry's `model` is not used; the model is the one set on the repo's cloud task
(Sonnet).

The local process a launch starts is a watcher, so the fleet still tracks a
pid, a log, a worktree and an outcome file, and everything downstream of the
launch (fate resolution, stall sweeps, PR creation, rework, the role chain)
works as it does for a local worker.

### The flow

1. **Launch.** The dispatcher creates the worktree as for `claude-code`, then
   starts `python -m charlie_work.cloud_session.watch` in it, behind
   `cloud.launch_prefix` so a secret store can put the fire token into that one
   process. The sidecar records the command that releases the session if the
   watcher dies (`release_argv`). Before it publishes anything the watcher stops
   the issue's earlier session; when that stop is not delivered and the session
   is younger than `cloud.max_session_minutes` plus one poll interval, it starts
   nothing, logs `CLOUD_UNAVAILABLE` and the launch falls back.
2. **Publish.** The watcher pushes the worker's branch, clears any stale outcome
   branch, and pushes the prompt branch `fleet-prompt/issue-<n>-a<k>`: one file,
   `worker-prompt.md` (the cloud protocol followed by the worker prompt), in a
   parentless commit. `<k>` is the attempt number.
3. **Fire.** It fires the repo's cloud task over HTTPS with the prompt branch's
   name as the whole fire text. The task's stored prompt tells the session to
   fetch that branch and follow the file. The response carries the session's id
   and URL, which are saved in `issue-<n>.cloud-state.json` and logged.
4. **Work.** The session checks out the worker's branch, does the issue, pushes
   its commits there and, last, pushes the outcome branch
   `fleet-outcome/issue-<n>-a<k>` holding `worker-outcome.json` (including a
   `tests` object, and on a first dispatch the `pr_title` and `pr_body` the
   fleet opens the PR with; a rework carries neither, only an optional
   replacement `pr_body` and a `pr_comment`). It does not open the PR.
5. **Collect.** Every `cloud.poll_seconds` the watcher lists the two branches.
   Once the outcome branch holds a usable outcome, it fast-forwards the worktree,
   writes `.worker-outcome.json` (the file a local worker writes), deletes both
   aux branches, records the session finished and exits `0`. A push outcome
   (`push_succeeded`) is taken only once its `head_sha` is the worker's branch's
   head on origin and the worktree's fast-forward lands on it; a `blocked` or
   `verified_no_changes` outcome names no head and is taken as it stands (the
   worktree is still fast-forwarded when the branch moved). An outcome that never
   agrees with the branch, or none by `cloud.max_session_minutes`, ends in an
   exit code and a marker line instead (see
   [RUNBOOK.md](RUNBOOK.md#log-markers-and-exit-codes)).
6. **PR.** The daemon's existing no-PR path opens the pull request from the
   outcome's title and body. A PR the session opened anyway is adopted by the
   reconcile path.

A launch that cannot start a session ends with `CLOUD_UNAVAILABLE` last in the
log; a watcher that never ran leaves a log with no `CLOUD_WATCHER_START` line.
The failure classifier turns either into `cloud_unavailable`, which restricts the
`claude-cloud` entry for the repo's cloud task (30 minutes, doubling on each
consecutive failure up to 4 hours) without consuming a redispatch or rework cap,
so the next entry of the role chain launches and `role_fallback_selected` records
it. A repo with another task is not restricted. See
[Role chain](#role-chain-model-waterfall).

### The `cloud:` config section

| Field | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Kill switch. `false` behaves as a harness cap of 0: new launches move to the next role-chain entry. |
| `max_concurrent_sessions` | `5` | How many cloud sessions may be live across the fleet. Used when `fleet.max_concurrent_sessions_by_harness` has no `claude-cloud` entry, which otherwise wins. Cloud sessions do not count against the host-wide session cap; a repo's `dispatch.max_concurrent_sessions` still counts them. |
| `command` | `[]` | The `claude` CLI invocation the watcher uses to message a running session. Empty means `["claude"]`. No placeholder is expanded. |
| `poll_seconds` | `60` | How often the watcher looks for the session's outcome. At least 1. |
| `max_session_minutes` | `120` | How long the watcher waits before it tells the session to stop and exits as a failed launch (`CLOUD_SESSION_TIMEOUT`). At least 1. |
| `worker_env` | `{}` | Merged into the watcher's environment after sanitisation. A key naming a billing variable (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, in any case) is rejected at config load. |
| `trigger_id` | `""` | The repo's cloud scheduled task, fired to start each session. Empty behaves as a harness cap of 0, as does an empty `fire_token_env`. Per-repo: set it in the repo's own config layer, never in this repo. |
| `fire_token_env` | `""` | The name of the environment variable that holds that task's token. The token itself never appears in config. A billing variable's name is rejected at config load. Per-repo. |
| `launch_prefix` | `[]` | argv put before the watcher command, so a secret store can inject the token variable into the watcher alone. Required whenever `fire_token_env` is set: an empty prefix would leave the variable in the daemon's environment, which hands it to every local worker the daemon starts, so the fleet gives `claude-cloud` a cap of 0 and the doctor reports an error. No placeholder is expanded. Per-repo. |
| `strip_session_footer` | `true` | Remove the tail a Claude cloud session appends to issue/PR bodies and conversation comments authored by the daemon's own GitHub account. The pass scans open items only, uses the pass's cached open-issue/open-PR lists as its change detector, and retries a failed edit on a later pass. Set one `false` in the fleet config to disable it fleet-wide. |
| `allow_public_repo` | `false` | The watcher publishes the worker prompt on a branch of `origin`, which anyone can read when the repo is public. Before it publishes, the watcher checks the repo's visibility (read by the launcher with the fleet's `gh` login and passed to it) and refuses (`CLOUD_UNAVAILABLE`, the launch falls back) when the repo is public or the visibility cannot be read, unless this is `true`. Setting it is the operator's approval to put worker prompts on a public repo. Per-repo. |

Every `claude` command this feature runs (the watcher, the stop message and the
release process) is started with `ANTHROPIC_API_KEY` and
`ANTHROPIC_AUTH_TOKEN` removed from its environment, so it uses the
subscription login; the fire token is a per-task token on that subscription.

```yaml
worker:
  harness: claude-cloud
  fallbacks:
    - {harness: claude-code, model: claude-sonnet-5-5}
cloud:
  trigger_id: trig_XXXX
  fire_token_env: CLOUD_FIRE_TOKEN_<REPO>
  launch_prefix: ["<secret store>", "run", "CLOUD_FIRE_TOKEN_<REPO>", "--"]
```

### Preflight and operation

`charlie doctor --adapter-probe` runs `claude cloud CLI probe`,
`claude cloud billing`, `claude cloud task`, `claude cloud repo visibility` and
`claude cloud token exposure` whenever `claude-cloud` is the primary *or* any
fallback entry. Setting up a repo's task and token, stopping a
session by hand, what each log marker means and the signals to act on are in
[RUNBOOK.md](RUNBOOK.md#cloud-workers-claude-cloud).

## Cross-family review flow (removed)

The automatic non-Claude "second opinion" pass this section used to document
— which ran a `codex`-via-Devin-CLI model against every non-draft PR's diff
inside `review()` — was deleted wholesale by Phase 2 of the role-config
refactor, along with its regeneration-budget bookkeeping (issue #1099) and
its `agent:human-needed` escalation reason. There is no config knob that
reinstates it.

The bounded rescue tier (fires only after rework-cycle exhaustion, not on
every PR) still runs a comparable non-Claude second-opinion pass internally,
but it is not an operator-invoked workflow — see
[RUNBOOK.md](RUNBOOK.md#handling-agenthuman-needed-escalations) for how that
tier's outcome surfaces.

## Role chain (model waterfall)

Both roles may name ordered fallbacks after their primary (issue #2086):

```yaml
worker:
  harness: devin-shell
  model: swe-2
  fallbacks:
    - {harness: claude-code, model: claude-sonnet-5-5}
reviewer:
  harness: claude-code
  model: claude-opus-5-5
  fallbacks:
    - {harness: devin-shell, model: swe-2, effort: high}
```

- **Selection.** Every worker launch (fresh, remote rework, local rework --
  all through the one launch permit) and every reviewer launch (remote and
  local review lanes) calls `role_selection.select_role_entry`: the first
  chain entry whose `(harness, model)` is not restricted in the **quota
  ledger** (`<fleet_dir>/role_quota_ledger.json`) at launch time. The chosen
  entry is stamped on the session sidecar (`role_entry`: role, harness,
  model, `chain_index`); a launch past the primary emits
  `role_fallback_selected` listing each skipped entry and its `until`.
- **Learning.** When a worker or reviewer death is classified
  `rate_limited` / `quota_exhausted` (worker failure classification, the
  stalled rate-limit defer, the stalled-review sweep, a launch-time reviewer
  quota hit), the ledger restricts the `(harness, model)` stamped on *that*
  session until the classified reset. Writes are atomic and monotonic
  (a shorter window never shortens an active one); entries only expire.
  Sessions launched before this shipped carry no stamp and record nothing.
- **Per-repo windows.** `throttled_until` (workers) and `reviewer_quota`
  (reviewers) keep blocking for a chained role unless the ledger explains
  them -- a window that ends no later than the latest ledger restriction on
  a chain entry is *covered*, and the launch proceeds on the selected entry.
  An operator hold or any other unexplained window still blocks. When every
  entry is restricted the launch defers exactly as the per-repo window
  always did (`provider_throttled` / `reviewer_quota_probe_backoff`, plus
  `chain_retry_at`).
- **Unchanged without fallbacks.** A chain of length 1 never reads the
  ledger: per-repo throttles, the reviewer probe backoff and its single-probe
  recovery behave exactly as before. The ledger is still written from its
  sessions, so a chained repo elsewhere in the fleet learns from them.
- **Downstream.** Reap and classification read the harness from the
  sidecar's own type, so a fallback session is classified as what it ran on.
  Worker prompts use the slash-command skills loop only when every chain
  harness can load every declared skill.

## Fleet dispatch loop

Fleet-level commands compose the single-repo loops across every repo in the
user-level registry (`fleet_registry.py`) under one global concurrency budget
(`fleet.global_max_concurrent_sessions` for workers;
`fleet.global_max_concurrent_reviews` for reviewers). A repo joins the registry
automatically the first time any command loads its config (`touch_repo()`), so
there is no explicit "register" step — run charlie once against a repo and it is
enrolled.

```powershell
# Aggregate roll-call across every registered repo (read-only, dry-run per repo)
charlie fleet status

# Dispatch-only wave across all registered repos, sharing the global budget
charlie fleet work --limit 3

# Full intake -> work -> review -> merge pass across all registered repos
charlie fleet bash-rats --limit 3

# Restrict either command to specific repos (overrides the oldest-last_seen order)
charlie fleet work --repos owner/repo-a,owner/repo-b
```

`fleet work` / `fleet bash-rats` walk the registry oldest-`last_seen`-first (or
the explicit `--repos` order), applying the per-repo
`dispatch.max_concurrent_sessions` cap and the fleet-global cap at every
dispatch path. Per-repo errors (a moved/broken repo) are isolated — one repo
failing never aborts the rest of the sweep. Each pass ends with a consolidated
**attention digest** (count of needs-attention events + orphan-sweep calls)
printed in the human-readable output and available under `data.digest` in
`--json`.

The fleet budget bounds worker *count*, not CPU/RAM — respect the cross-repo
xdist discipline in
[RUNBOOK.md](RUNBOOK.md#fleet-cross-repo-dispatch) when running many repos on
one host.

The on-demand `charlie why-charlie-hate-spec` command (an explicit
cross-family pass over a design doc or spec file, independent of the
PR-review path above) was deleted along with the rest of this subsystem;
there is no replacement command for reviewing a standalone spec file.
