# charlie-work

charlie-work turns GitHub issues into merged pull requests. A deterministic orchestrator picks up eligible issues, sends each one to an isolated LLM worker, puts the resulting PR through review, and either merges it or hands it to a human.

## Language

### Issue lifecycle

**Ready**:
An issue that the operator, or a foreman acting under its charter, has marked as eligible for automation. It is the only way into the lifecycle.
_Avoid_: Approved, enabled, armed

**Dispatchable**:
A Ready issue with no active or terminal state and no gate holding it back. Only dispatchable issues get a worker.
_Avoid_: Eligible, pending

**Queued**:
The issue has been handed to the manual adapter, but nothing has confirmed that a worker started.
_Avoid_: Scheduled

**In progress**:
A worker has actually been launched against the issue.
_Avoid_: Running, active (active is the name for the whole set of in-flight states)

**PR open**:
The issue's worker has published a pull request. The issue stays in this state after approval until the PR merges.

**Reviewing**:
The issue's PR is being reviewed.

**Needs rework**:
The review asked for changes and the rework cap has not been hit yet.

**Done**:
The issue's PR merged. All other lifecycle states are cleared.
_Avoid_: Closed, shipped

**Review ready**:
The successful end state for an issue from a local source that has no remote. The worker's branch is the deliverable, and a human reviews and merges it. This is not an escalation.

**Active state** / **Terminal state**:
The two groups of lifecycle states. An active state means work is in flight. A terminal state means automation has stopped touching the issue. An issue in either group is not dispatchable.

**Escalation**:
Handing an issue from automation to people. It can be caused by a blocked verdict, an exhausted cap, or a mechanical failure, and it always ends in Human needed or Operator queue.
_Avoid_: Blocked (blocked is only a verdict), stuck

**Human needed**:
The terminal state for an escalation that needs a human judgment call.
_Avoid_: Blocked

**Operator queue**:
The terminal state for a mechanical escalation, such as an infrastructure failure. It keeps Human needed free for real judgment calls.

**Dependency gate**:
Keeps an issue out of dispatch while it declares an open blocking issue.

**Escape hatch**:
A label that only a human applies to waive one gate for one issue or PR, for example the collect-gate exemption or the cross-repo override. The automated state machine never adds or removes it.
_Avoid_: Override label, bypass

### Dispatch and workers

**Orchestrator**:
The deterministic Python hub. It reads state, decides what happens next, and launches workers. It never does the coding itself.
_Avoid_: Agent, bot

**Worker**:
One hermetic LLM coding process scoped to a single issue, running in its own worktree.
_Avoid_: Agent (agent is only the label namespace), session, spoke (only for the architecture diagram), bot

**Operator**:
The human who runs charlie-work, or an interactive session acting for them. The operator arms issues, records verdicts, applies escape hatches, and resolves escalations. A foreman is not an operator; it holds only the authority its charter grants.
_Avoid_: Orchestrating agent, user, agent

**Adapter**:
The mechanism the orchestrator uses to launch a worker on a given harness (manual, command, Devin, Claude Code, API). It returns immediately and never waits for the worker to finish.
_Avoid_: Harness, backend, driver

**Host port**:
A seam onto something the host provides (wall/monotonic clock, process liveness, live-session count, worker/reviewer launch), with a real and a fake implementation, reached via `host.current()` or `app.host`.
_Avoid_: Adapter (reserved for the worker-launch mechanism)

**Git probe**:
A named git question about the orchestrator's own repository or one of its worktrees (is this commit an ancestor of that one, where does this ref point, how many commits ahead) that answers yes, no or inconclusive. The caller owns what an inconclusive answer means; no shared deferral cap applies, unlike the Worker liveness probe's `max_inconclusive_probe_deferrals`.
_Avoid_: Git port, Host port (a Git probe has no fake implementation)

**Sidecar**:
The durable record of one launched worker. The orchestrator reads it back to decide the worker's fate.
_Avoid_: Manifest, session file

**Terminal record**:
The durable record of how one launched worker's process exited: its exit code, its duration and, for a worker, a copy of its outcome file. A watcher that polls the process, and never waits on it, writes it beside the sidecar when the process exits. It is unrelated to Terminal state, which is a group of lifecycle states.
_Avoid_: Terminal status file, terminal-status record

**Watcher**:
The local process that stands in for one cloud session. It publishes the prompt, starts the session, waits for the outcome the session pushes, brings the session's commits into the worktree, writes the ordinary outcome file and exits, so the fleet tracks a pid, a log and a worktree as it does for any worker. The work itself happens in the cloud session, not in the watcher. It is not the process that writes a Terminal record.
_Avoid_: Cloud worker (the session does the work), proxy, stand-in

**Prompt branch**:
The single-file branch `fleet-prompt/issue-<n>-a<k>` a watcher pushes to the repo's origin before it starts a session: one commit with no parent, holding the cloud protocol and the worker prompt as `worker-prompt.md`. Its name is the whole text that starts the session. `<k>` is the attempt number, and the watcher deletes the branch when it finishes.
_Avoid_: Prompt ref, task branch

**Outcome branch**:
The single-file branch `fleet-outcome/issue-<n>-a<k>` a cloud session pushes when it is done: one commit with no parent, holding `worker-outcome.json`. For a push outcome the watcher trusts it only once the worker's own branch on origin is at the commit the outcome names; a blocked or verified-no-changes outcome names no commit and is taken as it stands. `<k>` is the attempt number, so a superseded session's outcome is never read as the current one's.
_Avoid_: Result branch, report branch

**Writer marker**:
The file in a worktree's root that names the process currently writing in that checkout (pid, process start time and session id). A launch writes it after the worker starts, so a second dispatch into the same worktree can detect a live occupant.
_Avoid_: Worktree marker

**Role chain**:
The ordered list of (harness, model) entries a role may launch on: the configured primary, then its `fallbacks`. Each launch picks the first entry the quota ledger does not restrict, and records that entry on the worker's sidecar.
_Avoid_: Waterfall (only in prose about the feature), fallback list, model rotation

**Quota ledger**:
The fleet-wide record of which (harness, model) pairs are restricted by a provider quota or rate limit, and until when. Entries are learned from a classified worker or reviewer death and keyed by what that session actually ran on, never by config. They only expire; nothing clears them early. The one exception is a **Harness block**, which a probe clears.
_Avoid_: Throttle (the per-repo window), rate-limit cache

**Harness block**:
A quota-ledger record (key `<harness>|*`) that a harness's CLI cannot authenticate, so every launch on it fails the same way whatever the issue, repo or model. It is learned from a `harness_auth_failed` death (distinct from `provider_auth`, the api harness's own failure), charged to no cap, alerted once per episode, and cleared by proof: a credential check, then one real launch that outlives the survival period. `fleet.harness_auth_block_enabled` is its kill switch.
_Avoid_: Auth throttle, login window

**Rework**:
A new worker run against an existing PR to address review findings or conflicts.
_Avoid_: Retry, fix-up

**Rework cap**:
The maximum number of rework rounds allowed on one PR. When it runs out, the issue goes to the rescue tier or is escalated.

**Rescue tier**:
One optional last attempt after the rework cap runs out and before a human gets involved: rework by a stronger model, then review by a model from a different family.
_Avoid_: Salvage

**Salvage**:
Publishing a PR from commits a worker left stranded, for example because it was superseded or exited without pushing.
_Avoid_: Rescue, park

**Stranded**:
The fate of a worker that left commits only in its own worktree, never pushed. Stranded work is salvaged, or parked on a repo with no remote.
_Avoid_: Pushed (pushed means the commits are on the remote)

**Park**:
Keeping a worker's commits on their branch in a repo with no remote, so the issue can end in Review ready. This is the no-remote counterpart of salvage.
_Avoid_: Salvage

### Review and merge

**Janitor gate**:
The deterministic check a PR must pass before any LLM review starts. It costs nothing in model spend.
_Avoid_: Pre-check, lint gate

**Review packet**:
A snapshot of the diff, checks, and metadata that a reviewer judges a PR against.

**Review checkout**:
The detached checkout of a PR's head commit that a reviewer runs in, keyed by PR number. It never shares a worker's branch or worktree, and it is removed when the review ends or its launch fails.
_Avoid_: Review worktree

**Reviewer**:
A worker launched in the review role, not the coding role.

**Reviewer cap**:
The fleet-wide limit on live reviewers (`fleet.global_max_concurrent_reviews`), counted across every registered repo and enforced under the fleet launch lock. It is separate from the worker budget (`fleet.global_max_concurrent_sessions`) and stacks on the per-repo `review_dispatch.max_concurrent_reviews`. `0` disables it.

**Review claim**:
The hold one PR head has on a Reviewer: its stage (pending, dispatched, failed, completed, or none), its attempt count and its streaks, kept on the PR record in `state.json`.
_Avoid_: Review lock, dispatch slot, Reviewer claim

**Claimable**:
A PR head whose Review claim allows a new Reviewer to be claimed now. Distinct from Dispatchable, which is about issues. The code predicate keeps its older name, `_is_review_dispatchable`, because tests pin it.
_Avoid_: Dispatchable (for PRs), eligible

**Verdict**:
The result of reviewing one PR head: approved, request changes, or blocked. The recorded verdict is what authorizes a merge.
_Avoid_: Decision, outcome

**Blocked**:
The verdict saying a PR cannot proceed without a human. It causes an escalation to Human needed. It is not a lifecycle state of its own.
_Avoid_: Using it as a label or state name

**Merge path**:
The steps that take an approved PR to merged, either directly or through a merge queue handoff.
_Avoid_: Merge lane

**Local path**:
The review-and-merge flow for a repo that has no remote and no PRs. Its successful end state is Review ready.
_Avoid_: Local lane

**Local merge gate**:
The asynchronous full-suite check on the Local path between an approved Verdict and the base advance. It launches the suite as a detached process, reads its result on a later Repo pass, and advances the base only for a head and base the suite passed; a red suite goes to Rework, and an anomaly it cannot resolve goes to the Operator queue as an Escalation. The relaunch counters (resync, orphan and infra) count how often the gate relaunched the suite because the base or head moved, because the runner died without a result, or because of a timeout or killed run, each capped per Gate episode. A green pairing is the head and base a passing suite tested, kept while a deferred base advance is retried so the suite does not run again.
_Avoid_: full-suite gate, merge-gate suite

**Gate claim**:
The in-flight record of one Local merge gate suite run, kept on the PR record in the State cache: the runner's pid and start-time fingerprint, start time, log, head, base and suite argv. It is cleared when the run resolves or is aborted, while the relaunch counters survive the clear. It is not `charlie claim`, the Operator command that records or releases an Operator claim on an issue.

**Gate episode**:
One approved PR record's run through the Local merge gate, from its first suite launch to a terminal resolution: merge, Rework or Escalation. A gate abort (the record leaves approved, its head moves or its branch no longer resolves) does not end it. The relaunch caps count per episode, and `charlie unescalate` also resets the counters.

**Merge queue handoff**:
Passing an approved PR to the external merge queue instead of merging it directly. A handed-off PR is not yet merged.
_Avoid_: Auto-merge

**Reconcile**:
Finding and repairing drift between the lifecycle state and what really happened on GitHub, for example a PR someone merged by hand.
_Avoid_: Sync, mop-up (mop-up is the command name)

### Passes, fleet and supervision

**Repo pass**:
One orchestrator iteration over one repo: reconcile, supervise, dispatch, review, merge. It runs once and does not repeat.
_Avoid_: Loop, a bare "pass" without saying which kind

**Fleet**:
The layer that runs repo passes across every registered repo under one shared concurrency budget.
_Avoid_: Supervisor

**Fleet pass**:
One round across every registered repo in the fleet, made up of one repo pass per repo.

**Lane**:
One repo's share of a fleet pass, run alongside the other repos' lanes.
_Avoid_: Using "lane" for the local path or the merge path

**Lane opener**:
The one step that turns a registered repo into a Lane for a fleet pass, or into the reason it gets none this pass. It holds the repo's supervisor lock from opening until the Lane closes.
_Avoid_: Lane factory, lane builder

**Fleet registry**:
The fleet's record of every registered repo, kept in `fleet.json` in the fleet directory: each repo's root, state directory, config path, last-seen time and recorded retirement. Code reads it through one typed reader.
_Avoid_: fleet.json (that is the file), registry dict

**Registered repo**:
One entry in the fleet registry, keyed by owner/name. Its root may be unrecorded, and is then never taken to be the current directory.
_Avoid_: fleet repo, entry

**Stale entry**:
A registered repo whose root is unrecorded or no longer exists. A fleet pass skips and reports it, and removes a dated one after the grace period.
_Avoid_: dead repo, phantom entry

**Retired repo**:
A registered repo whose own config sets `fleet.retired`. While it still has live work it runs in wind-down (reaping and verdict ingestion only: no new Worker, Reviewer, merge-gate suite or tracker commit); once quiescent its Lane is skipped. It stays in the fleet registry.
_Avoid_: removed repo, disabled repo

**Reap sweep**:
The fleet's out-of-band reap of dead review claims and stalled Reviewers in each registered repo, run on its own schedule apart from the fleet pass and without the repo's lock. It is not a Lane.
_Avoid_: reap lane

**Loop**:
A long-running process that repeats passes on a fixed cadence and can relaunch itself after a self-deploy.
_Avoid_: Using "loop" for a single pass

**Supervisor**:
The sweep inside each repo pass that checks worker health and applies tripwires. The code calls it the stalled sweep.
_Avoid_: Fleet, daemon

**Dead-worker sweep**:
The sweep inside each repo pass that owns what happens to a worker that is no longer alive: failure classification, restart intensity, park or salvage, and sidecar reap. `charlie mop-up --fix` runs it too.
_Avoid_: Dead-session sweep, dead-session lane

**Worker health**:
How the supervisor classifies a live worker: healthy, slow, stalled, runaway, dead, or orphaned.

**Worker fate**:
The single classification of a launched worker, read back from its sidecar and what it left behind. While the worker lives, its fate is its worker health. Once it exits, its fate is one of completed, pushed without a PR, stranded, blocked, throttled, or crashed. A worker that recorded its result counts as finished even if it is still running, or exited with an error while shutting down. Only evidence from the current dispatch counts toward its fate. Every decision about what happens to the worker's issue next starts from its fate.
_Avoid_: Outcome (the worker's own report is only one input), status

**Tripwire**:
A configured limit on a worker (stall, wall-clock time, no-progress loop, cost) that triggers an intervention when crossed.
_Avoid_: Watchdog, alarm

**Launch stall**:
A tripwire for a worker that is alive but whose log has stayed frozen at the launch shim marker past the launch grace; the supervisor kills it and the dead-worker sweep reclaims its issue.

**Restart intensity**:
How many times a stuck worker has been redispatched automatically. When it hits its cap, the issue is escalated instead of redispatched again.

**Workflow run**:
One run of a GitHub Actions workflow for one commit, identified by its run ID. It can be listed, re-run or cancelled through GitHub. It belongs to GitHub, not to the orchestrator: it is not a Repo pass, a Fleet pass or a Worker.
_Avoid_: A bare "run" (it already names a Repo pass, a Worker launch and `GitHub.run`), build

### Foreman

**Foreman**:
A delegated manager with a written, narrow authority. It owns one outcome, files and arms the issues that deliver it, and raises items for the operator. It never codes, reviews or merges, and it is a client of the orchestrator, not part of it.
_Avoid_: Bot, manager agent, planner, operator

**Charter**:
The operator-authored file that states a foreman's outcome, repo, authority and bounds. Only a human edits it.
_Avoid_: Config, prompt

**Foreman pass**:
One deterministic iteration over every foreman: decide whether each needs a Turn, and run it where it does. It runs once and does not repeat.
_Avoid_: Tick, loop, a bare "pass"

**Turn**:
One Collect, Decide, Apply cycle for one foreman. Collect and Apply are code; Decide is the single model call.
_Avoid_: Session, run, model turn (that is one step inside a launch)

**Briefing**:
The deterministic document a Turn hands to the model: the charter, the foreman's memory, and what changed since the last Turn.
_Avoid_: Context, prompt

**Action**:
One proposed side effect in a Turn's output. It has no effect until the Apply step accepts it, and Apply can refuse it.
_Avoid_: Tool call, command

**Item**:
Something a foreman needs from, or reports to, the operator: a decision, a permission request or a report. An item never expires and never answers itself.
_Avoid_: Ticket, alert, escalation (that is a lifecycle event)

**Authored issue** / **Tracked issue**:
The two kinds of issue a foreman owns, both marked by its ownership label. It filed an authored issue and may amend or withdraw it. The operator handed it a tracked issue by adding the label, and the foreman may only watch it and comment on it.
_Avoid_: Adopted, child issue

**Degraded**:
A foreman state meaning "keeps planning and reporting, but its new issues stay unarmed". A structural limit sets it — the breaker or the unattended limit — and it clears when the cause clears. It is a foreman state, not a lifecycle state.
_Avoid_: Broken, failed (that is faulted), paused (that is the operator's)

**Breaker**:
The escalation-rate tripwire: when a foreman's escalation rate over its newest finished issues exceeds the configured multiple of the repo's non-foreman baseline, the foreman goes degraded and a decision item asks the operator to confirm or correct course.
_Avoid_: Circuit breaker (that is the transport's), probation

### State and instrumentation

**Lifecycle state**:
An issue's position in the lifecycle, as recorded in its GitHub labels. That is the only authoritative record. Everything else is derived from it.
_Avoid_: Status

**State cache**:
The orchestrator's local mirror of lifecycle and PR state. It is derived and never takes precedence over the labels.
_Avoid_: State, database

**Event**:
An append-only record of something the orchestrator did or observed. The unlimited history of events is the audit trail.
_Avoid_: Log line

**Correlation ID**:
The identifier that ties together every event from one pass.

**Request**:
One GitHub operation as data (a REST call, a GraphQL document or a gh CLI command), independent of how it is delivered. A request goes into the guarded transport and an outcome (a response or a typed failure) comes out; the transport owns retry, the circuit breaker, dry-run and token handling.
_Avoid_: gh call, HTTP plan

**Transport fallback**:
Re-sending a failed request through the gh CLI for that one call, when the failure is a connect error, an unavailable token or an adapter defect. The `gh_transport: gh` kill switch sends every request that way.
_Avoid_: gh call, HTTP plan

**Edge client**:
The one object charlie-work hands to ci_fleet for ci_fleet's one-method `run(argv)` protocol. It accepts only the read-only `["api", PATH]` reads ci_fleet sends and refuses everything else. It is reached through `GitHubLike.ci_fleet_client()`. The provisioning and scale-down hand-offs, which mint runner tokens, use the separate provisioning client instead.
_Avoid_: Adapter (reserved for worker launch), Host port, fleet client

### Flow measures

**Lead time**:
How long an issue takes from becoming Ready to reaching Done.
_Avoid_: Cycle time (that is the sum of stage times), turnaround

**Stage time**:
How long an issue spends in one lifecycle state before it leaves that state. An issue that goes back to a state it already left (for example rework sending it back to In progress) builds up stage time across every visit.

**Capped demand**:
Time when dispatchable issues are waiting and the concurrency budget they need is already full. It separates a fleet held back by its budget from one with no work to do.
_Avoid_: Backlog (that is the count of waiting issues, not the time spent at the cap), starvation

### Owned by ci_fleet (defined there, not here)

**Runner allocation**:
Starting and parking CI runners that are already registered, to shift capacity between repos. charlie-work only supplies its config.

**Parked runner**:
A runner that is still registered but has been stopped on purpose. It reports as offline.
