# Cloud execution: fleet workers as Claude cloud sessions

Status: approved (2026-12-11, after the spike below)

Plan: [`docs/plans/2026-12-11-cloud-execution.md`](../plans/2026-12-11-cloud-execution.md).
The plan's Spec section moves here when Task 8 marks this design `built`.

## Summary

A new worker harness, `claude-cloud`, runs a worker as a Claude Code cloud session on the
operator's subscription. The fleet's local process for it is a watcher
(`charlie_work.cloud_session.watch`) that stands in for the session: it publishes the prompt on a
single-file prompt branch, starts the session by firing the repo's cloud scheduled task with that
branch's name, waits for the session to push the work branch and a single-file outcome branch,
fast-forwards the local worktree, writes the ordinary local outcome file, removes both branches
and exits. Every other part of the fleet (PR creation, review, merge gate, fallback) sees an
ordinary local worker.

## Findings (spike, 2026-12-11)

The spike ran on Windows with Claude Code CLI 2.1.337 on its claude.ai login and neither billing
variable set, against a private pilot repo on a pushed scratch branch.

### The CLI starts a cloud session only from a terminal

| Form | Result |
|---|---|
| `claude --cloud "<text>" --name <n>` with stdin not a terminal | exit 1 in 1 s: `Error: --cloud requires an interactive terminal.` |
| `claude -p "<text>" --cloud --name <n> --output-format json` | exit 1: `Error: --cloud cannot be combined with --print.` (the message adds that starting a new cloud session is interactive only) |
| `claude --bg --cloud "<text>"` | exit 1: `--bg and --cloud can't be combined.` |

`claude --help` lists no other way to start one, and the changelog to 2.1.346 mentions none. A
headless `claude -p` turn may not fire a cloud scheduled task either: the call is refused as
needing the operator's approval, and listing the tool in `--allowedTools` does not change that.

### A cloud scheduled task, fired over HTTPS, does everything the design needs

One task per repo holds the repository, the environment, the model, the allowed tools and a fixed
stored prompt. The operator makes it on claude.ai and generates its API token there (shown once;
generating a new one revokes the old).

- **Request:** `POST https://api.anthropic.com/v1/claude_code/routines/<trigger id>/fire` with
  `Authorization: Bearer <token>`, `anthropic-version: 2023-06-01`,
  `anthropic-beta: experimental-cc-routine-2026-04-01`, `Content-Type: application/json` and body
  `{"text": "<prompt branch name>"}`.
- **Response:** HTTP 200 in about 1.3 s,
  `{"claude_code_session_id": "cse_...", "claude_code_session_url": "https://claude.ai/code/cse_...", "type": "routine_fire"}`.
- **Token scope:** reusable (two fires in a row with one token both started sessions) and bound
  to its task: the same token fired at another task got 401
  `Token is not authorized for this routine`.
- **Fire text:** reaches the session as a second user message marked as data; the stored prompt
  must opt in to it. An empty fire made the session reply `NO-PAYLOAD` and stop, as its prompt
  says.
- **Session start:** the model was running about 5 s after the fire, on the repo's default branch
  and with the task's model (a Sonnet model was set and reported).
- **Concurrency:** two fires 8 s apart gave two sessions running at once. A disabled task with no
  schedule still fires.
- **Messaging:** `claude -p "<text>" --cloud <cse id> --output-format json` reaches a running
  session with no terminal: exit 0 in about 3 s, `{"ok": true, ...}`. A stop message sent while
  the session was running a command was obeyed, and it pushed nothing more.
- **Branch channel:** the session fetched the prompt branch, checked out the work branch, pushed
  one commit, and pushed a parentless outcome commit 18 s after the fire. The host read it,
  `parse_outcome` accepted it, and its `head_sha` equalled the work branch's head.
- **Documented, not tested:** 30 fires an hour per task (shared with manual runs) and 100 API
  fires an hour per account. The endpoint is labelled experimental.
- **Connectors:** a new task gets the account's connectors attached until they are cleared.

### The watcher, end to end

The prototype watcher, given the task's trigger id and the name of the variable holding its token,
ran once against the real task on a fresh branch with a one-file prompt. It exited 0 after 37 s.
By then the session had pushed the work branch, the local worktree had been fast-forwarded, and
the local outcome file had been written with `push_succeeded`, `head_sha`, `pr_title`, `pr_body`,
the `tests` object and `pr_created: false`. Both aux branches were gone from the remote afterwards.

### The token reaches the watcher alone

The token sits in the host's secret store and reaches the watcher through a launch prefix of the
form `<secret store> run <NAME> --`, the same shape the fleet's supervisor launch already uses for
a secret. Started from an argv list through `Popen`:

- the prefix passed the child's exit code through;
- the variable reached the child;
- `taskkill /T` on the wrapper's pid, which is what `process_utils.kill_process_tree` runs, ended
  the whole chain down to the watcher.

## Decisions the findings forced

- `driver.ClaudeCloudRoutine` replaces the CLI start. `start` fires the task, with the token read
  from the variable `cloud.fire_token_env` names. With no trigger id or no token it fires nothing
  and fails the start, which the role chain turns into a fallback. `send` stays on the CLI.
- `bootstrap.TASK_PROMPT` is the fixed stored prompt for every repo's task.
  `bootstrap.build_fire_text` is the only fire text: one prompt branch name, refused if it is
  anything else.
- Protocol rule 1 tells the session to fetch and check out the work branch, since a fired session
  starts on the default branch.
- `cloud.trigger_id`, `cloud.fire_token_env` and `cloud.launch_prefix` are per-repo config, set in
  each repo's own config layer and never in this repo. An empty trigger id behaves as a cap of 0,
  so the harness, which ships on, is inert in a repo with no task.
- The doctor checks that the variable reaches the watcher by running a no-op through the prefix.
  It never fires the task.

## Where a harness's cap is read

One function, `fleet_harness_caps.effective_harness_caps(config)`, returns the live-session
ceiling per harness for the dispatching repo. The concurrency governor, the fleet launch lock
gate and both per-harness gates in `worker_launch_gates` read it, and nothing else reads
`fleet.max_concurrent_sessions_by_harness` directly. `config` is the repo's own layered config,
so a repo's `cloud.trigger_id` reaches the fleet-level caps through it.

- A harness whose registry entry is `remote` (named in the map or in the worker chain) has `0`
  when `cloud.enabled` is false or `cloud.trigger_id` is blank, whatever the map says: that is the
  kill switch, and a repo with no task cannot launch. When the cloud is enabled and has a trigger,
  the cap is the harness's entry in `fleet.max_concurrent_sessions_by_harness`, else
  `cloud.max_concurrent_sessions`.
- Any other harness has its map entry, or no ceiling. A repo whose chain has no remote harness and
  no map reads an empty mapping, so it takes no fleet walk and no fleet lock because of this.

The cap-0 rule makes a role chain that leads with `claude-cloud` move to its next entry in a repo
with no cloud task, through the same path an exhausted per-harness cap takes.

Sessions are counted per side. The governor subtracts the live sessions of every `remote`
harness (`live_session_count.host_live_count`) from the fleet total before it reaches
`fleet.global_max_concurrent_sessions`, and counts them by adapter kind against their own cap.
The census total behind `count_fleet_live_sessions` is unchanged: self-deploy and boot repair
defer on it because a watcher runs from the same venv.

## When a watcher dies

A watcher that is killed (a stall reap, a daemon stop, a host reboot) leaves its session running.
`watch.release_session` is the one place that ends a session: it sends the stop message, removes
the prompt and outcome branches, and records the session finished only once the stop was
delivered. The next attempt's watcher calls it before it starts; the reap calls it too, so an
issue that is never redispatched does not leave a session running.

The reap never calls it inline: a release is a CLI send and two branch pushes over the network,
and the dead-worker sweep must not wait on a worker's network. The launch stores the release
command in the worker's sidecar (`release_argv`, an argv list with no secret). On a reap whose
session record is unfinished, `WorkerView.reap_sidecar` starts that command, with
`--expect-session <id> --expect-attempt <n>` of the session it just read, as a detached process
(`python -m charlie_work.cloud_session.watch --release-only ...`), emits
`cloud_session_release_started` and returns. The process runs git and the CLI from the repo root
and logs to `issue-<n>.cloud-release.log`, which also receives its standard error, so a failure
before it can log (a stale interpreter, a usage error) leaves a trace. A record with no session
id gets no release: an empty pin would match a newer record. The process exits 8 when the stop
was not delivered, leaving the record unfinished for the next attempt.

A reap can be followed at once by a redispatch, whose watcher releases the old session itself and
then saves a newer record. `release_session` therefore acts only on the session and attempt it was
told to expect (a record holding another one is left alone, and the process exits 0).

The release process, the watcher and the next attempt's watcher all write the record, so every
write goes through `state.save` or `state.save_finished`, both under `advisory_file_lock` on the
record. `save_finished` re-reads the record inside the lock and finishes it only while it still
holds the session being released, unfinished; a newer record, a finished one or none is left as
it is. The lock is held around reading and writing the file only, never across the stop message
or the branch removals, so a writer waits at most for another writer's file operations. A writer
that cannot get the lock in time fails as a value (a logged watcher error, or exit 8 in release
mode) and leaves the record as it was.

## Open questions

1. What the fire endpoint answers when the plan's usage limit is reached: a non-200 at fire time
   (an immediate fallback), or a session that starts and is refused inside (bounded only by
   `cloud.max_session_minutes`). The pilot watches `CLOUD_SESSION_TIMEOUT` events for this.
2. Whether the fire caps bind at fleet scale.
