# Cloud Execution Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fleet workers run as Claude cloud sessions on the operator's subscription, so the fleet host carries only the daemon's control loop for them, with automatic fall-back to the local harnesses whenever the cloud is unavailable.

**Architecture:** A new worker harness, `claude-cloud`, whose local process is not the worker but a small *watcher* that stands in for a cloud session. The watcher publishes the prompt on a single-file branch, starts the session by firing the repo's cloud scheduled task with the prompt branch's name, waits for the session to push an outcome on another single-file branch, fast-forwards the local worktree to the session's commits, writes the same `.worker-outcome.json` a local worker writes, and exits. Because the fleet still sees a pid, a log, a worktree and an outcome file, every downstream consumer (fate resolution, stall and dead-worker sweeps, PR creation, rework, the role chain) works unchanged; the translation happens once, at the launch seam.

**Tech Stack:** Python 3.13, stdlib only for the new package (`subprocess`, `argparse`, `json`, `dataclasses`, `urllib.request`); git plumbing (`hash-object`, `mktree`, `commit-tree`, `ls-remote`); one cloud scheduled task per repo, fired over HTTPS with that task's own token; the `claude` CLI (2.1.337 or later) on its claude.ai login, to message a running session; pytest.

## Global Constraints

- **Subscription only.** No code path may use a pay-per-use API key. Every `claude` invocation made by this feature runs with `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` removed from its environment (`driver.subscription_env`). The fire token is a per-task token on the operator's subscription: a fire bills the plan. Never add an API-key fallback.
- **The fire token is a secret.** It never appears in code, tests, docs, config files, logs or command lines. Config names the environment variable that holds it (`cloud.fire_token_env`); the variable reaches the watcher through `cloud.launch_prefix` (on the fleet host, a secret-injection wrapper such as `secretenv run <NAME> --`). The variable must not be named `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN`. A repo's trigger id and token variable name live in that repo's own config layer, never in this repo.
- **No spend or turn caps.** Do not add token, cost or turn limits. Loops are bounded structurally (the watcher's `max_session_minutes` deadline, the existing redispatch limits).
- **No GitHub-hosted Actions runners.** Nothing in this plan moves CI to paid runners.
- **Private repos may leave the host; a public destination needs the operator.** Cloud sessions may be started for private repos. Never start one for a repo whose visibility is public without the operator's say-so.
- **This repo is public** and CI runs a private-slug check: never write the name of a private sibling repo, host or person in code, tests, docs, commit messages, issues or PR text here.
- **Ships on.** Once `claude-cloud` is in a role chain it is active; `cloud.enabled: false` (or a harness cap of 0) is the kill switch. Do not add a second opt-in flag.
- **Fall back per launch, with an event.** A cloud launch that cannot start must end in the next role-chain entry being used, and `role_fallback_selected` must record it.
- **Opus is judge-only.** A cloud worker never runs an Opus model.
- **Tests:** `uv run --active pytest -q --tb=short <files>`; in an isolated worktree with its own `.venv` drop `--active`. Run only the files you changed and their direct dependents; CI runs the full suite.
- **Never** `uv run`/`uv sync` in the operator's main checkout of this repo; work in a worktree. Never bypass git hooks. Commit format `<type>(<scope>): <subject>`, subject at most 72 characters, no attribution lines.
- **Comments** describe the code as it is: no history, no "now", no issue numbers as narration.
- Line numbers below are from `main` at `0ef0c3bb`. Locate by symbol name; the numbers are a hint.

---

## Spec

### Why

Measured on the fleet host (8 cores, 16 threads): the worker and reviewer *sessions* cost 0.2 to 0.6 threads in total. The load that slows the host is what the sessions cause: workers' local test runs (about 1.5 test processes on average with 5 workers), the self-hosted CI job for every push to every fleet PR (3 to 8 threads each, bursty), and the antivirus scanning everything the fleet and CI write (1 to 4.5 threads). Cloud execution removes the first and the worktree churn behind part of the third now, and is the precondition for removing most of the second (Phase 3).

### What is known (probe and documentation, 2026-12-11)

| Fact | Source |
|---|---|
| `claude --cloud "<description>"` creates a session only from an interactive terminal. With stdin not a terminal it exits 1 (`--cloud requires an interactive terminal`); with `-p` it exits 1 (`--cloud cannot be combined with --print`); with `--bg` it exits 1. | Task 0 spike, 2.1.337 |
| A cloud scheduled task holds a repository, an environment, a model, allowed tools, connectors and a stored prompt. `POST https://api.anthropic.com/v1/claude_code/routines/<trig_id>/fire` with `Authorization: Bearer <per-task token>`, `anthropic-version: 2023-06-01`, `anthropic-beta: experimental-cc-routine-2026-04-01` and body `{"text": "..."}` answers 200 `{"claude_code_session_id": "cse_...", "claude_code_session_url": "...", "type": "routine_fire"}` in about 1.3 s. The token is reusable; a token for another task gets 401. The text reaches the session as data the stored prompt must opt in to. A disabled or unscheduled task still fires. | Task 0 spike; vendor docs |
| Fire caps (documented, untested): 30 an hour per task, shared with manual runs; 100 API fires an hour per account. The endpoint is labelled experimental. | vendor docs |
| A fired session starts on the repo's default branch, with the task's model (`init: model=claude-sonnet-5-5` observed); the model is running about 5 s after the fire. | Task 0 spike |
| `claude -p "<msg>" --cloud <cse_id> --output-format json` queues a message into a running session without a terminal: exit 0 in about 3 s, `{"ok": true, "session_id": ..., "url": ...}`. A stop message sent this way was obeyed. | Task 0 spike |
| A session can fetch a second branch, push to the work branch, and push a parentless commit to a new branch: fire to outcome branch on origin took 18 s for a one-file change. | Task 0 spike |
| A script holding only the fire token has no status, transcript or cancel call. | vendor docs (absence) |
| Each new task gets the account's connectors attached unless they are cleared. | Task 0 spike |
| The cloud VM is Linux, 4 cores, 15 GB. A full dependency sync took 21 s and an 11,000-test suite 168 s; 74 tests failed only for want of host resources. | probe |
| The cloud GitHub proxy refuses branch deletion, non-branch pushes and GraphQL (`gh pr create`, `gh issue`); REST through `gh api` works for attached repos but posting a commit status returned 403; a push may update any branch. | docs and probe |
| Cloud usage counts against the plan's limits; there is no separate VM charge and no documented concurrency cap. | docs |
| Text a session posts to GitHub gets a "Generated by" footer that no setting removes. | probe |
| The other vendor's cloud mode refuses to start on the operator's plan (`billing_restricted`). | probe |

### What is not known

1. What the fire endpoint answers when the plan's usage limit is reached (a non-200 at fire time, or a session that starts and is refused inside the VM). The first ends in a fallback at once; the second is bounded only by the watcher's deadline.
2. Whether the fire caps bind at fleet scale (30 fires an hour per repo covers 5 concurrent sessions of 20 minutes or more, with room for redispatch).

### Design decisions

- **The watcher is the worker, as far as the fleet can tell.** The alternative, teaching every pid-based consumer about pid-less remote sessions, touches the liveness seam, fate evidence, the launch-result rule (`ok` needs a pid), the phantom-pid check, ghost counting, both sweeps and the kill path. The watcher keeps all of them untouched and costs one sleeping process per session.
- **Branches are the channel.** Host and session share nothing but the repo. The prompt goes out as `fleet-prompt/issue-<n>-a<k>` holding `worker-prompt.md`; the outcome comes back as `fleet-outcome/issue-<n>-a<k>` holding `worker-outcome.json`. Each is one file in one parentless commit, so neither carries repo history, neither can be merged by accident, and the watcher deletes both when it finishes. `<k>` is the attempt number, so a superseded session's outcome can never be mistaken for the current one.
- **The session does not open the PR.** Its proxy refuses `gh pr create`, and anything it posts carries the footer. The outcome carries `pr_title` and `pr_body`; the daemon's existing no-PR path opens the PR with its own writer and its closing-reference check. A PR that a session opens anyway is adopted by the existing reconcile path; nothing forbids it.
- **One task per repo, one fixed stored prompt.** Each repo that runs cloud workers has one cloud scheduled task (no schedule; disabled or not, it only ever fires through the API), holding that repo, the environment, a Sonnet model, no connectors, and the stored prompt `bootstrap.TASK_PROMPT`. The fire text is the prompt branch name and nothing else (`bootstrap.build_fire_text` refuses anything else). The protocol and the unmodified worker prompt travel in the prompt file. One task per repo, not one for several, so each session clones only its own repo and each repo has its own fire cap.
- **The token reaches only the watcher.** The daemon's environment does not hold it; `cloud.launch_prefix` wraps the watcher command so the secret store injects the variable into that one process.
- **An outcome is trusted only when the branch agrees.** A push outcome must name a 40-character `head_sha`, and the watcher accepts it only once origin's work branch is at that commit.
- **A session is let go of in one place.** `watch.release_session` sends the stop message, deletes the two branches and marks the record finished. The watcher calls it before starting a new attempt; the fleet calls it when it reaps a dead watcher.
- **The watcher's log is fresh while the watcher lives.** It logs each poll, so the stall sweep never reaps a healthy wait. A silent session is bounded by the watcher's own deadline (`cloud.max_session_minutes`), not by log staleness.
- **Cloud sessions do not consume host slots.** They are counted against their own cap (`cloud.max_concurrent_sessions`), not against the host-bound session caps.
- **The provider is behind a protocol.** `driver.CloudDriver` has two methods, `start` and `send`. A second provider is a second class, not a second harness design. None is built until its cloud mode starts on the subscription. If the CLI gains a non-interactive start, it is a second Claude class beside `ClaudeCloudRoutine`, and the task and token become optional.

### Phases

- **Phase 1 (this plan, Tasks 0 to 9):** cloud workers, with fallback, caps, reaping, a doctor probe, docs and a pilot.
- **Phase 2 (own plan, after the pilot):** cloud reviewers. Same watcher shape: the session reads the PR branch, pushes `fleet-review/pr-<n>-<sha8>` holding `review-decision.json`, and the watcher hands it to `review_decision.record_decision`. Entry condition: Phase 1's pilot signals are green. Acceptance: a cloud review produces the same verdict file a local reviewer does, a stale-head verdict is rejected, and reviewer fallback works through the reviewer role chain.
- **Phase 3 (own plan):** run the host's heavy test job once per PR, at the merge gate, instead of on every push. The cloud outcome's `tests` object is the evidence that a push was tested; the consumer workflow's heavy job runs only when the daemon marks the PR ready to merge. Entry condition: Phase 1 outcomes carry `tests` for at least 20 PRs and the first host CI run on those PRs passes at least as often as for local workers. This phase, not Phase 1, removes the largest share of host load.

---

## File Structure

New, all under `src/charlie_work/`:

| File | Responsibility |
|---|---|
| `cloud_session/__init__.py` | empty package marker |
| `cloud_session/aux_branch.py` | push, read, list and delete single-file branches; push and fast-forward the work branch |
| `cloud_session/outcome.py` | validate the outcome JSON a session pushed; the two shared filenames |
| `cloud_session/driver.py` | `CloudDriver` protocol, `CloudStart`, `ClaudeCloudRoutine` (fire to start, CLI to send), `post_json`, `subscription_env` |
| `cloud_session/bootstrap.py` | the protocol text, the prompt file, the task's stored prompt, the fire text, the stop message |
| `cloud_session/state.py` | the per-issue record of the session a watcher started |
| `cloud_session/watch.py` | the watcher loop, `release_session`, the `python -m` entry point |
| `cloud_worker.py` | `launch_cloud_worker`: builds the watcher command and calls `launch_claude_worker` |
| `cloud_config.py` | `CloudConfig`, the `cloud:` config section |
| `event_levels/cloud_session_release_started.level` | level for the one new event kind |

Modified: `harnesses.py`, `adapter_fate_profile.py`, `adapters.py`, `claude_code.py` (sidecar suffix map only), `worker.py` (`iter_workers`, `reap_sidecar`), `config.py` (one import, one field), `orchestration/misc_adapters.py`, `failure_classifier.py`, `role_quota_ledger.py`, the concurrency governor, `doctor.py`, and docs.

**The seven `cloud_session` modules and their 39 tests (30 channel, 9 watcher) already exist, tested, in the spike's working folder outside this repo** (`prototype/cloud_session/`, `prototype/test_cloud_session.py`, `prototype/test_watch.py`); the implementer is given its path. Tasks 1 and 2 move them in; they are not to be rewritten from the descriptions here. They were run on Windows against real local git remotes; two Windows defects were found and fixed that way (text-mode stdin corrupting `mktree` input, and deleting an absent branch not being an error).

---

### Task 0: Spike (done 2026-12-11) and its record

The spike ran against the pilot repo before this plan's first PR; its record is the Findings section of `docs/design/2026-12-11-cloud-execution.md` (this task writes it from the private spike notes), and the facts table above carries its results. In short: the CLI starts a cloud session only from a terminal, so starting goes through the repo's cloud scheduled task and its fire endpoint; the CLI does message a running session; the branch channel works from inside a session; and the prototype watcher ran once end to end against the real task (fire to fast-forwarded worktree with a valid local outcome in 37 s, aux branches removed afterwards). The prototype already carries the resulting changes (`driver.ClaudeCloudRoutine`, `bootstrap.TASK_PROMPT` and `build_fire_text`, and protocol rule 1 telling the session to fetch and check out the work branch, since a fired session starts on the default branch).

**Files:**
- Create: `docs/design/2026-12-11-cloud-execution.md`

- [ ] **Step 1: Write the design doc** with Status `approved` and a "Findings" section summarising the private spike notes the implementer is given: the refused CLI forms with their exact errors, the fire endpoint's request and response shapes, token scope and reuse (with the 401 for another task's token as the control), the timings, and the per-repo task setup. Leave out every private repo name, trigger id, session id, host name and person's name; say "the pilot repo".
- [ ] **Step 2: Commit:** `docs(design): cloud execution spike findings`.

**Per-repo setup (operator, once per repo; in the RUNBOOK section of Task 8):** create a cloud scheduled task on claude.ai with no schedule, the repo as its only source, the default environment, a Sonnet model, connectors cleared, and the stored prompt `bootstrap.TASK_PROMPT`; generate its API token; store the token in the host's secret store under a name of the operator's choosing; put the trigger id, that variable name and the launch prefix in the repo's own config layer.

---

### Task 1: Branch channel, outcome validation, driver

**Files:**
- Create: `src/charlie_work/cloud_session/__init__.py` (empty), `aux_branch.py`, `outcome.py`, `driver.py`, `bootstrap.py` (copy from `prototype/cloud_session/`; `bootstrap.py` comes here because the channel tests cover its fire text and task prompt)
- Test: `tests/test_cloud_session_channel.py` (copy of `prototype/test_cloud_session.py`)

**Interfaces — Produces:**
- `aux_branch.AuxBranchError(RuntimeError)`
- `aux_branch.push_file_branch(repo: Path, branch: str, filename: str, content: str) -> str` (returns the commit)
- `aux_branch.push_head(repo: Path, branch: str) -> None`
- `aux_branch.fast_forward(repo: Path, branch: str) -> str` (returns the new HEAD)
- `aux_branch.remote_heads(repo: Path, branches: Sequence[str]) -> dict[str, str]`
- `aux_branch.read_file_branch(repo: Path, branch: str, filename: str) -> str | None`
- `aux_branch.delete_branch(repo: Path, branch: str) -> bool`
- `outcome.OUTCOME_FILENAME = "worker-outcome.json"`, `outcome.PROMPT_FILENAME = "worker-prompt.md"`
- `outcome.parse_outcome(text: str) -> dict[str, Any] | None`
- `driver.BILLING_ENV`, `driver.subscription_env(environ: Mapping[str, str]) -> dict[str, str]`
- `driver.CloudStart(ok: bool, session_id: str = "", url: str = "", output: str = "", returncode: int | None = None)`
- `driver.CloudDriver` (Protocol): `name: str`; `start(description, *, cwd, session_name, env) -> CloudStart`; `send(session_id, text, *, cwd, env) -> bool`
- `driver.FIRE_URL`, `driver.FIRE_HEADERS`, `driver.post_json(url, headers, body, timeout) -> tuple[int | None, str]`
- `driver.ClaudeCloudRoutine(trigger_id: str, token_env: str, command=("claude",), *, timeout_seconds=180, run=subprocess.run, post=post_json)`: `start` fires the task with the description as its text and reads the token from `env[token_env]`; with no trigger id or no token it returns a failed `CloudStart` and fires nothing; `send` runs the CLI

- [ ] **Step 1: Copy the test file** to `tests/test_cloud_session_channel.py` and change its import line to `from charlie_work.cloud_session import aux_branch, bootstrap, driver, outcome`.
- [ ] **Step 2: Run it and see it fail.** `uv run pytest -q --tb=short tests/test_cloud_session_channel.py`. Expected: collection error, `No module named 'charlie_work.cloud_session'`.
- [ ] **Step 3: Copy the five source files** unchanged into `src/charlie_work/cloud_session/`.
- [ ] **Step 4: Run it and see it pass.** Expected: `30 passed`. The suite's autouse fixture that blocks real CLI binaries (`conftest.py`, `_no_real_cli_binaries`) must not interfere: these tests call real `git` only; the driver tests inject both `run` and `post`, so no test reaches the CLI or the network, and the driver tests inject `run`. If the fixture blocks `git`, mark the git-backed tests with whatever marker the suite already uses for real-git tests (search `tests/` for `git init` to find it) rather than weakening the fixture.
- [ ] **Step 5: Lint.** `uvx ruff check src/charlie_work/cloud_session tests/test_cloud_session_channel.py && uvx ruff format --check src/charlie_work/cloud_session tests/test_cloud_session_channel.py`. Expected: clean.
- [ ] **Step 6: Commit.** `feat(cloud): branch channel, outcome validation and session driver`.

---

### Task 2: Protocol text, session record, watcher

**Files:**
- Create: `src/charlie_work/cloud_session/state.py`, `watch.py` (copy from `prototype/cloud_session/`)
- Test: `tests/test_cloud_session_watch.py` (copy of `prototype/test_watch.py`)

**Interfaces — Consumes:** everything Task 1 produces.

**Interfaces — Produces:**
- `bootstrap.STOP_TEXT: str`
- `bootstrap.build_prompt_file(prompt_text: str, *, branch: str, outcome_branch: str) -> str`
- `bootstrap.PROMPT_BRANCH_PREFIX = "fleet-prompt/"`, `bootstrap.TASK_PROMPT: str` (the stored prompt for each repo's task)
- `bootstrap.build_fire_text(prompt_branch: str) -> str` (raises `ValueError` for anything but one prompt branch name)
- `state.CloudSessionState(attempt, session_id, url, prompt_branch, outcome_branch, started_at, finished=False)` with `.finish()`
- `state.state_path(sessions_dir: Path, issue_number: int) -> Path` (`issue-<n>.cloud-state.json`)
- `state.load(path) -> CloudSessionState | None`, `state.save(path, state) -> None`
- `watch.WatchConfig(issue_number, branch, worktree, sessions_dir, prompt_text, local_outcome_filename=".worker-outcome.json", poll_seconds=60.0, max_session_minutes=120.0, session_label="fleet")`
- `watch.run(cfg, driver, *, env, sleep=time.sleep, monotonic=time.monotonic, log=print) -> int`
- `watch.release_session(sessions_dir, issue_number, repo, driver, *, env, log=print) -> CloudSessionState | None`
- `watch.main(argv: list[str] | None = None) -> int`
- Exit codes `EXIT_OK = 0`, `EXIT_START_FAILED = 3`, `EXIT_OUTCOME_INVALID = 4`, `EXIT_BRANCH = 5`, `EXIT_TIMEOUT = 6`
- Log markers `MARK_UNAVAILABLE = "CLOUD_UNAVAILABLE"`, `MARK_OUTCOME_INVALID = "CLOUD_OUTCOME_INVALID"`, `MARK_TIMEOUT = "CLOUD_SESSION_TIMEOUT"`

- [ ] **Step 1: Copy the test file** to `tests/test_cloud_session_watch.py`; change its imports to `from charlie_work.cloud_session import aux_branch, bootstrap, state, watch` and `from charlie_work.cloud_session.driver import CloudStart`.
- [ ] **Step 2: Run it and see it fail** (`No module named ... state`).
- [ ] **Step 3: Copy the two source files** unchanged.
- [ ] **Step 4: Run it and see it pass.** Expected: `9 passed`.
- [ ] **Step 5: Audit the worker prompt for host-bound instructions.** Render one real worker prompt (`orchestration/prompt_ops.py`, `_write_worker_prompt`; a dry-run dispatch writes it under the sessions directory). List every instruction that assumes the fleet host: absolute host paths, a shared virtualenv, a host-only tool. For each one not already covered by rules 1 to 6 of `bootstrap._PROTOCOL`, add one numbered rule to `_PROTOCOL`, and one assertion to `test_completed_session_lands_in_the_worktree` that the delivered prompt contains it. Do not fork or edit the worker prompt itself: the protocol header is the single place cloud differences live.
- [ ] **Step 6: Lint, then commit.** `feat(cloud): session watcher with protocol, state and release`.

---

### Task 3: Register the harness

**Files:**
- Create: `src/charlie_work/cloud_config.py`
- Modify: `src/charlie_work/harnesses.py` (`HarnessCapabilities`, `HARNESS_REGISTRY`), `src/charlie_work/config.py` (import, `OrchestratorConfig`), `src/charlie_work/adapter_fate_profile.py` (`_build_profiles`), `src/charlie_work/claude_code.py` (`_ADAPTER_SIDECAR_SUFFIXES` and the record-kind set beside it), `src/charlie_work/worker.py` (`iter_workers`)
- Test: `tests/test_cloud_harness_registration.py`; extend `tests/test_config_role_registry.py` and `tests/fixtures/config_rejection_matrix.json` the way the commit that added the `opencode` harness did (`git show 862af6a9 --stat`)

**Interfaces — Produces:**
- `HarnessCapabilities.remote: bool = False` ("sessions of this harness run off the fleet host; they are not counted against host session caps")
- `HARNESS_REGISTRY["claude-cloud"]`
- `CloudConfig` and `OrchestratorConfig.cloud`
- sidecar file `issue-<n>.cloud.json`, `WorkerView.adapter_kind == "claude-cloud"`

- [ ] **Step 1: Write the failing test.**

```python
"""The claude-cloud harness is registered everywhere a worker harness must be."""

from __future__ import annotations

from charlie_work import adapter_fate_profile, harnesses
from charlie_work.claude_code import _ADAPTER_SIDECAR_SUFFIXES
from charlie_work.config import OrchestratorConfig


def test_registry_entry() -> None:
    cloud = harnesses.HARNESS_REGISTRY["claude-cloud"]
    assert cloud.worker is True
    assert cloud.review is False
    assert cloud.adapter_kind == "claude-cloud"
    assert cloud.remote is True
    assert cloud.requires_model is False
    assert "claude-cloud" in harnesses.WORKER_HARNESSES


def test_only_the_cloud_harness_is_remote() -> None:
    remote = {name for name, caps in harnesses.HARNESS_REGISTRY.items() if caps.remote}
    assert remote == {"claude-cloud"}


def test_fate_profile_covers_the_harness() -> None:
    profile = adapter_fate_profile.profile_for("claude-cloud")
    assert profile is not None
    assert profile.harness == "claude-cloud"
    assert profile.writes_terminal_record is True
    assert profile.account_error_detection is False


def test_sidecar_suffix() -> None:
    assert _ADAPTER_SIDECAR_SUFFIXES["claude-cloud"] == "cloud"


def test_config_defaults_ship_on() -> None:
    cloud = OrchestratorConfig().cloud
    assert cloud.enabled is True
    assert cloud.max_concurrent_sessions == 5
    assert cloud.poll_seconds == 60
    assert cloud.max_session_minutes == 120
    assert cloud.command == ()
    assert (cloud.trigger_id, cloud.fire_token_env, cloud.launch_prefix) == ("", "", ())


def test_a_billing_variable_cannot_hold_the_fire_token() -> None:
    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        CloudConfig(fire_token_env="ANTHROPIC_API_KEY")
```

- [ ] **Step 2: Run it and see it fail** (`KeyError: 'claude-cloud'`).

- [ ] **Step 3: Add the capability field and the registry entry** in `harnesses.py`. Add to the `HarnessCapabilities` docstring, after the `requires_model` paragraph:

```
    ``remote``: sessions of this harness run off the fleet host. The local
    process is a watcher that waits for the remote session, so such a session
    is counted against the harness's own cap and not against host session caps.
```

add the field `remote: bool = False` after `requires_model`, and the entry after `"opencode"`:

```python
    # Claude cloud session, worker-only: cloud_worker.py launches a local
    # watcher (cloud_session.watch) that stands in for the session.
    "claude-cloud": HarnessCapabilities(
        worker=True,
        review=False,
        adapter_kind="claude-cloud",
        skill_dirs=(".claude/skills",),
        remote=True,
    ),
```

- [ ] **Step 4: Create `cloud_config.py`.**

```python
"""``cloud:`` config section -- settings for the claude-cloud worker harness.

Lives outside ``config.py`` for the same reason ``opencode_config.py`` does,
and is re-exported there as the type of ``OrchestratorConfig.cloud``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated

from .config_validation import CommandTemplate, Coerced, NonNeg, Typed


@dataclass(frozen=True)
class CloudConfig:
    """Settings for ``worker.harness: claude-cloud`` (or a ``claude-cloud``
    fallback entry).

    ``enabled``: kill switch. ``False`` behaves as a session cap of 0: the role
    chain moves to its next entry.

    ``max_concurrent_sessions``: how many cloud sessions may be live across the
    fleet. Cloud sessions are counted here and not against host session caps.

    ``command``: the ``claude`` CLI invocation the watcher uses; empty means
    ``("claude",)``.

    ``poll_seconds``: how often the watcher looks for the session's outcome.

    ``max_session_minutes``: how long the watcher waits before it tells the
    session to stop and exits as a failed launch.

    ``worker_env``: merged into the watcher's environment after sanitisation.

    ``trigger_id``: the repo's cloud scheduled task, fired to start each
    session. Empty behaves as a session cap of 0. Set it in the repo's own
    config layer, never in this repo.

    ``fire_token_env``: the name of the environment variable that holds that
    task's token. The token itself never appears in config. A name in
    ``driver.BILLING_ENV`` is rejected at load: those are stripped.

    ``launch_prefix``: argv put before the watcher command, so a secret store
    can inject the token variable into the watcher alone (for example
    ``["secretenv", "run", "<NAME>", "--"]``). Empty means the variable must
    already be in the daemon's environment.
    """

    enabled: Annotated[bool, Typed] = True
    max_concurrent_sessions: Annotated[int, Typed, NonNeg] = 5
    command: Annotated[tuple[str, ...], CommandTemplate(set())] = ()
    poll_seconds: Annotated[int, Typed, NonNeg] = 60
    max_session_minutes: Annotated[int, Typed, NonNeg] = 120
    worker_env: Annotated[dict[str, str], Coerced] = field(default_factory=dict)
    trigger_id: Annotated[str, Typed] = ""
    fire_token_env: Annotated[str, Typed] = ""
    launch_prefix: Annotated[tuple[str, ...], CommandTemplate(set())] = ()

    def __post_init__(self) -> None:
        if self.fire_token_env in BILLING_ENV:
            raise ValueError(
                f"cloud.fire_token_env must not be {self.fire_token_env}: "
                "that variable is removed so cloud sessions bill the subscription"
            )
```

(`from .cloud_session.driver import BILLING_ENV`. If the config package already has a rejection mechanism the matrix test exercises, use it instead of `__post_init__`, and add a row to `config_rejection_matrix.json` for `fire_token_env: ANTHROPIC_API_KEY`.)

Check `config_validation.CommandTemplate`'s constructor before relying on `CommandTemplate(set())`; if it rejects an empty placeholder set, use the annotation `OpenCodeConfig.command` uses and state in the docstring that no placeholder is expanded.

- [ ] **Step 5: Wire the section into `config.py`:** `from .cloud_config import CloudConfig` beside the `OpenCodeConfig` import, and `cloud: CloudConfig = field(default_factory=CloudConfig)` beside the `opencode` field of `OrchestratorConfig`.

- [ ] **Step 6: Add the fate profile.** In `adapter_fate_profile.py` add, beside `_opencode_record_failure`:

```python
def _cloud_record_failure(*args: Any, **kwargs: Any) -> tuple[str | None, str | None]:
    """Late-bound ``claude_code.update_worker_record_with_failure_classification`` (claude-cloud)."""
    from . import claude_code

    return claude_code.update_worker_record_with_failure_classification(
        *args, adapter_kind="claude-cloud", **kwargs
    )
```

and in `_build_profiles`, copy the whole current `"opencode"` entry (it has more fields at HEAD than when it was added), rename it `"claude-cloud"`, and set: `harness="claude-cloud"`, `view_kinds=frozenset({"claude-cloud"})`, `record_failure=_cloud_record_failure`, `log_digest=None`, `releases_blocked_tool=False` (a watcher holds no tool pipe), and leave the sidecar access as opencode has it. Lead it with the comment:

```python
        # A claude-cloud session's local process is the watcher; its record is
        # a ClaudeWorkerRecord sidecar like opencode's, and its log is the
        # watcher's own output plus the CLI text it echoes on a failed start.
```

- [ ] **Step 7: Add the sidecar suffix** `"claude-cloud": "cloud"` to `_ADAPTER_SIDECAR_SUFFIXES` in `claude_code.py`, and add `"claude-cloud"` to the set defined just below it that names the kinds whose sessions are `ClaudeWorkerRecord` sidecars.

- [ ] **Step 8: Read the sidecars in `iter_workers`** (`worker.py`), after the opencode block:

```python
    # Read claude-cloud sidecars (issue-<n>.cloud.json): the same
    # ClaudeWorkerRecord shape, written for the watcher process.
    for record in read_worker_records(sessions_dir, adapter_kind="claude-cloud"):
        workers.append(_from_claude_record(record, repo_key))
```

- [ ] **Step 9: Run the new test and the registry tests.** `uv run pytest -q --tb=short tests/test_cloud_harness_registration.py tests/test_config_role_registry.py tests/test_adapter_profile_sidecar_access.py tests/test_worker_fate_seams.py`. Expected: all pass. A failure in a test that enumerates harnesses (a hard-coded expected set) is the test telling you another list needs the new name: add it there.
- [ ] **Step 10: Commit.** `feat(cloud): register the claude-cloud worker harness`.

---

### Task 4: Launcher and dispatcher

**Files:**
- Create: `src/charlie_work/cloud_worker.py`
- Modify: `src/charlie_work/adapters.py` (`_ADAPTER_DISPATCHERS`, a new `_run_claude_cloud_adapter`), `src/charlie_work/orchestration/misc_adapters.py` (`_adapter_settings`)
- Test: `tests/test_cloud_worker.py` (model: `tests/test_opencode_worker.py`), and one routing test beside `tests/test_charlie_work_dispatch_adapters.py::test_claude_code_dispatch_routes_and_labels`

**Interfaces — Consumes:** `launch_claude_worker` (`claude_code.py`), `OrchestratorConfig.cloud`, `WORKER_OUTCOME_FILENAME` (`config.py`).

**Interfaces — Produces:**
- `cloud_worker.ADAPTER_KIND = "claude-cloud"`
- `cloud_worker.watcher_command(sessions_dir: Path, repo_root: Path, config: OrchestratorConfig) -> tuple[str, ...]`
- `cloud_worker.launch_cloud_worker(issue_number: int, branch: str, prompt_text: str, *, repo_root: Path, sessions_dir: Path, worktrees_dir: Path | None = None, worker_env: dict[str, str] | None = None, rework: bool = False, recovery: dict[str, Any] | None = None, base_ref: str = "", config: OrchestratorConfig | None = None) -> ClaudeWorkerRecord`

- [ ] **Step 1: Write the failing tests** in `tests/test_cloud_worker.py`. Use the fixtures `tests/test_opencode_worker.py` uses to stub the process launch and the worktree (read its first 80 lines; reuse them, do not invent new ones). Three tests:

```python
def test_watcher_command_is_the_module_with_safe_path(tmp_path: Path) -> None:
    config = OrchestratorConfig()
    command = cloud_worker.watcher_command(tmp_path / "sessions", tmp_path / "repo", config)
    assert command[:4] == (sys.executable, "-P", "-m", "charlie_work.cloud_session.watch")
    assert command[command.index("--issue") + 1] == "{issue_number}"
    assert command[command.index("--branch") + 1] == "{branch}"
    assert command[command.index("--prompt-path") + 1] == "{prompt_path}"
    assert command[command.index("--sessions-dir") + 1] == str(tmp_path / "sessions")
    assert command[command.index("--local-outcome-filename") + 1] == WORKER_OUTCOME_FILENAME
    assert command[command.index("--session-label") + 1] == "fleet-repo"
    assert command[command.index("--trigger-id") + 1] == ""
    assert command[command.index("--fire-token-env") + 1] == ""
    assert command[-2:] == ("--claude-command", "claude")


def test_launch_prefix_comes_before_the_interpreter(tmp_path: Path) -> None:
    config = OrchestratorConfig(
        cloud=CloudConfig(
            trigger_id="trig_x", fire_token_env="FIRE_X", launch_prefix=("wrap", "FIRE_X", "--")
        )
    )
    command = cloud_worker.watcher_command(tmp_path / "s", tmp_path / "repo", config)
    assert command[:4] == ("wrap", "FIRE_X", "--", sys.executable)
    assert command[command.index("--trigger-id") + 1] == "trig_x"
    assert command[command.index("--fire-token-env") + 1] == "FIRE_X"


def test_launch_runs_exactly_the_watcher_command(...) -> None:
    # Launch through the stubbed process launcher; then:
    assert record.adapter_kind == "claude-cloud"
    assert record.error is None and record.pid is not None
    expected = [
        part.format(prompt_path=record.prompt_path, issue_number=7, branch="agent/issue-7-x")
        for part in cloud_worker.watcher_command(sessions_dir, repo_root, config)
    ]
    assert list(record.command) == expected  # nothing appended: no model pin, no CLI flags
    assert (sessions_dir / "issue-7.cloud.json").exists()


def test_launch_materializes_no_venv(...) -> None:
    # The worktree needs no virtualenv: nothing runs tests on the host.
    assert not (Path(record.worktree_path) / ".venv").exists()
```

- [ ] **Step 2: Run and see them fail** (`No module named 'charlie_work.cloud_worker'`).

- **Checked during the spike (no step):** with a prefix the tracked pid is the wrapper's. The fleet stops workers with `process_utils.kill_process_tree` (`taskkill /T /F` plus a survivor sweep), and on the host `taskkill /T` on a `secretenv run ... --` wrapper ended the whole chain (wrapper, its child, the venv launcher, the python child). The wrapper is an `.exe` on PATH, so a bare name resolves under `Popen`, and it passed the child's exit code through (6 in, 6 out). If an operator uses a wrapper that is not an `.exe` on PATH, `launch_prefix[0]` must be an absolute path; the doctor's token check (Task 8) runs through the prefix and catches it.

- [ ] **Step 3: Create `cloud_worker.py`.**

```python
"""Launch a claude-cloud worker.

The process this starts is the watcher (``cloud_session.watch``), which stands
in for a cloud session: the fleet tracks its pid, log, worktree and outcome
file exactly as it does a local worker's.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from .claude_code import ClaudeWorkerRecord, launch_claude_worker
from .config import WORKER_OUTCOME_FILENAME, OrchestratorConfig

ADAPTER_KIND = "claude-cloud"


def watcher_command(
    sessions_dir: Path, repo_root: Path, config: OrchestratorConfig
) -> tuple[str, ...]:
    """The watcher command template; the launcher expands the three placeholders.

    ``cloud.launch_prefix`` comes first so a secret store can put the fire
    token into this one process's environment.
    """
    cloud = config.cloud
    return (
        *cloud.launch_prefix,
        sys.executable,
        # -P: the working directory is a checkout a session may have written
        # to, so it must not be importable ahead of the standard library.
        "-P",
        "-m",
        "charlie_work.cloud_session.watch",
        "--issue",
        "{issue_number}",
        "--branch",
        "{branch}",
        "--prompt-path",
        "{prompt_path}",
        "--sessions-dir",
        str(sessions_dir),
        "--local-outcome-filename",
        WORKER_OUTCOME_FILENAME,
        "--poll-seconds",
        str(cloud.poll_seconds),
        "--max-session-minutes",
        str(cloud.max_session_minutes),
        "--session-label",
        f"fleet-{repo_root.name}",
        "--trigger-id",
        cloud.trigger_id,
        "--fire-token-env",
        cloud.fire_token_env,
        # Last: it takes the rest of the argv.
        "--claude-command",
        *(cloud.command or ("claude",)),
    )


def launch_cloud_worker(
    issue_number: int,
    branch: str,
    prompt_text: str,
    *,
    repo_root: Path,
    sessions_dir: Path,
    worktrees_dir: Path | None = None,
    worker_env: dict[str, str] | None = None,
    rework: bool = False,
    recovery: dict[str, Any] | None = None,
    base_ref: str = "",
    config: OrchestratorConfig | None = None,
) -> ClaudeWorkerRecord:
    """Create the worktree and start the watcher in it. Never raises."""
    resolved = config or OrchestratorConfig()
    return launch_claude_worker(
        issue_number,
        branch,
        prompt_text,
        repo_root=repo_root,
        sessions_dir=sessions_dir,
        worktrees_dir=worktrees_dir,
        command_template=watcher_command(sessions_dir, repo_root, resolved),
        env=worker_env,
        rework=rework,
        recovery=recovery,
        base_ref=base_ref,
        config=resolved,
        adapter_kind=ADAPTER_KIND,
        cli_pins=lambda command: command,
    )
```

- [ ] **Step 4: Run the launcher tests.** If `test_launch_runs_exactly_the_watcher_command` shows extra arguments, read `launch_claude_worker` between its command expansion (`part.format(**values)`) and the `Popen` call to find which branch appends them for an adapter kind it does not know, and gate that branch on the kind the way the `opencode` kind is gated. The command must reach the process unchanged.

- [ ] **Step 5: Add the dispatcher** in `adapters.py`, after `_run_opencode_adapter`, and register `"claude-cloud"` in `_ADAPTER_DISPATCHERS` the way `"opencode"` is registered (a per-request runner wrapped by `_launch_staggered`):

```python
def _run_claude_cloud_adapter(
    repo_root: Path,
    request: SessionRequest,
    sessions_dir: Path,
    settings: AdapterSettings,
) -> SessionDispatchResult:
    """Launch a claude-cloud worker. Mirrors ``_run_opencode_adapter``."""
    from .cloud_worker import ADAPTER_KIND, launch_cloud_worker

    model = settings.config.worker.model if settings.config else ""
    try:
        prompt_text = request.prompt_path.read_text(encoding="utf-8")
    except OSError as exc:
        _emit_launch_failed(
            repo_root,
            settings,
            request,
            harness=ADAPTER_KIND,
            model=model,
            error_class=launch_events.LAUNCH_ERR_PROMPT,
            error=str(exc),
        )
        return _result(request, adapter=ADAPTER_KIND, ok=False, error=str(exc))
    try:
        record = launch_cloud_worker(
            request.issue_number,
            request.branch_name,
            prompt_text,
            repo_root=repo_root,
            sessions_dir=sessions_dir,
            worktrees_dir=settings.worktrees_dir,
            worker_env=settings.worker_env,
            rework=request.rework,
            recovery=request.recovery,
            base_ref=settings.base_ref,
            config=settings.config,
        )
    except Exception as exc:
        return _launch_exc_result(
            repo_root, settings, request, adapter=ADAPTER_KIND, model=model, exc=exc
        )
    return _record_result(request, ADAPTER_KIND, record)
```

- [ ] **Step 6: Feed the section's environment to the adapter.** In `orchestration/misc_adapters.py::_adapter_settings`, add a branch beside the `opencode` one:

```python
    elif resolved_adapter == "claude-cloud":
        venv_source = None
        worker_env = self.config.cloud.worker_env
```

- [ ] **Step 7: Add the routing test** (copy `test_claude_code_dispatch_routes_and_labels`, set the harness to `claude-cloud`, assert the result's adapter is `claude-cloud` and the launcher received the request's branch and prompt).
- [ ] **Step 8: Run** `tests/test_cloud_worker.py tests/test_charlie_work_dispatch_adapters.py tests/test_worker_launch_gate.py tests/test_worker_launch_gate_guard.py`. Expected: all pass (the guard test proves the launch still goes through the single gated call site).
- [ ] **Step 9: Commit.** `feat(cloud): launch cloud workers through the watcher`.

---

### Task 5: An unavailable cloud moves the role chain on

A launch failure alone does not advance the role chain: the chain moves only when the quota ledger restricts an entry, and the ledger restricts on the kinds in `role_quota_ledger.RESTRICTING_FAILURE_KINDS`. Two cases must both end in a fallback: the CLI refusing to start a session because the plan's limit is reached (its text is echoed into the watcher log, so the existing limit patterns already classify it), and every other failed start (the watcher's `CLOUD_UNAVAILABLE` marker).

**Files:**
- Modify: `src/charlie_work/failure_classifier.py` (`classify_failure`), `src/charlie_work/adapter_fate_profile.py` (one new profile flag, passed through `classify_for`), `src/charlie_work/role_quota_ledger.py` (`RESTRICTING_FAILURE_KINDS`)
- Test: `tests/test_cloud_failure_classification.py`; extend `tests/test_role_chain.py`

**Interfaces — Produces:** failure kind `"cloud_unavailable"`; `AdapterFateProfile.cloud_marker_detection: bool = False`; `failure_classifier.CLOUD_UNAVAILABLE_COOLDOWN = timedelta(minutes=30)`.

- [ ] **Step 1: Read `classify_failure` end to end** (it is under 150 lines) and the two existing detection flags it takes (`account_error_detection`, `headless_permission_detection`), so the new flag follows their shape.
- [ ] **Step 2: Write the failing tests.**

```python
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def _log(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "issue-7.cloud.log"
    path.write_text(text, encoding="utf-8")
    return path


def test_marker_classifies_as_cloud_unavailable_with_a_cooldown(tmp_path: Path) -> None:
    log = _log(tmp_path, "CLOUD_UNAVAILABLE: no cloud session was created (exit 1)\nboom\n")
    kind, until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind == "cloud_unavailable"
    assert datetime.fromisoformat(until) == NOW + CLOUD_UNAVAILABLE_COOLDOWN


def test_a_provider_limit_in_the_echoed_output_wins_over_the_marker(tmp_path: Path) -> None:
    log = _log(tmp_path, "CLOUD_UNAVAILABLE: no cloud session was created (exit 1)\nusage limit reached\n")
    kind, _until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind in {"rate_limited", "quota_exhausted"}


def test_marker_is_ignored_for_harnesses_that_do_not_opt_in(tmp_path: Path) -> None:
    log = _log(tmp_path, "CLOUD_UNAVAILABLE: quoted in some tool output\n")
    assert classify_failure(log, now=NOW) == (None, None)


def test_a_timeout_or_bad_outcome_is_not_unavailability(tmp_path: Path) -> None:
    log = _log(tmp_path, "CLOUD_SESSION_TIMEOUT: no outcome after 120 minutes\n")
    assert classify_failure(log, cloud_marker_detection=True, now=NOW) == (None, None)


def test_cloud_unavailable_restricts_the_entry() -> None:
    assert "cloud_unavailable" in RESTRICTING_FAILURE_KINDS
```

and in `tests/test_role_chain.py`, one test built from the existing fallback test there: a chain of `claude-cloud` then a local harness, a recorded death of kind `cloud_unavailable` on the first entry, then `select_role_entry` returns the second entry and `role_fallback_selected` is emitted once.

- [ ] **Step 3: Run and see them fail.**
- [ ] **Step 4: Implement.** In `failure_classifier.py`: add `CLOUD_UNAVAILABLE_COOLDOWN = timedelta(minutes=30)`, add the keyword parameter `cloud_marker_detection: bool = False` to `classify_failure`, and after the provider-limit matching returns nothing, add:

```python
    if cloud_marker_detection and "CLOUD_UNAVAILABLE" in tail:
        return "cloud_unavailable", (resolved_now + CLOUD_UNAVAILABLE_COOLDOWN).isoformat()
```

using whatever local name the function gives the log tail and following its existing ISO formatting helper if it has one. Document the parameter in the docstring beside the other two flags. In `adapter_fate_profile.py`: add the field `cloud_marker_detection: bool = False` with the comment `# The watcher's CLOUD_UNAVAILABLE marker means "use another harness for a while".`, set it `True` on the `claude-cloud` profile, and pass it in `classify_for`. In `role_quota_ledger.py`: add `"cloud_unavailable"` to `RESTRICTING_FAILURE_KINDS` and extend the comment above it with: `` ``cloud_unavailable`` is not a quota window either, but it restricts for the same reason: the entry cannot launch for a while.``
- [ ] **Step 5: Run** the new file plus `tests/test_role_chain.py tests/test_opencode_fate.py tests/test_orphaned_worker_death_classification.py`. Expected: all pass.
- [ ] **Step 6: Commit.** `feat(cloud): fall back along the role chain when the cloud is unavailable`.

---

### Task 6: Cloud sessions use their own cap, not the host's

**Files:**
- Modify: the concurrency governor (`orchestration/reap_dispatch.py::_apply_concurrency_governor`), `fleet_registry.py::count_fleet_live_sessions`, and whichever function resolves `fleet.max_concurrent_sessions_by_harness` for `role_selection.reselect_within_harness_caps`
- Test: `tests/test_cloud_session_caps.py` (model: `tests/test_fleet_harness_cap.py`)

**Interfaces — Consumes:** `HarnessCapabilities.remote`, `CloudConfig.enabled`, `CloudConfig.max_concurrent_sessions`, `CloudConfig.trigger_id`.

- [ ] **Step 1: Read** `count_fleet_live_sessions`, `_apply_concurrency_governor` and `reselect_within_harness_caps`, and `tests/test_fleet_harness_cap.py`. Write down, in the design doc, the one function through which a harness's effective cap is read; if there are two, the first step is to make them one.
- [ ] **Step 2: Write the failing tests**, using the fixtures of `tests/test_fleet_harness_cap.py`:
  1. `test_remote_sessions_do_not_count_against_the_host_cap`: host cap 3, three live `claude-cloud` workers and no others → a local-harness dispatch is still permitted.
  2. `test_local_sessions_do_not_count_against_the_cloud_cap`: cloud cap 2, three live local workers → a `claude-cloud` dispatch is still permitted.
  3. `test_cloud_cap_is_enforced`: cloud cap 2, two live `claude-cloud` workers → the next selection for a `claude-cloud`-first chain returns the following entry (or defers when there is none), exactly as an exhausted per-harness cap does today.
  4. `test_cloud_disabled_behaves_as_cap_zero`: `cloud.enabled = False` → same result as test 3 with zero live sessions.
  4b. `test_cloud_without_a_trigger_behaves_as_cap_zero`: `cloud.trigger_id = ""` (the default, so every repo that has not set up a task) → same result as test 4. This keeps the shipped-on harness from failing every launch in repos with no task.
  5. `test_explicit_per_harness_cap_overrides_the_section_default`: `fleet.max_concurrent_sessions_by_harness = {"claude-cloud": 1}` wins over `cloud.max_concurrent_sessions = 5`.
- [ ] **Step 3: Implement at the single cap-reading point:** the effective cap for a harness is the explicit `max_concurrent_sessions_by_harness` entry when present; otherwise, for a harness whose registry entry is `remote`, `0` when `cloud.enabled` is false or `cloud.trigger_id` is empty, else `cloud.max_concurrent_sessions`; otherwise today's behaviour. Where live sessions are counted against a host-wide cap, exclude workers whose harness is `remote` (decide by `HARNESS_REGISTRY[...].remote`, never by comparing to the string `"claude-cloud"`).
- [ ] **Step 4: Run** the new file plus `tests/test_fleet_harness_cap.py` and the governor's existing tests. Expected: all pass.
- [ ] **Step 5: Commit.** `feat(cloud): count cloud sessions against their own cap`.

---

### Task 7: Reaping a dead watcher lets the session go

A watcher that is killed (stall reap, daemon stop, host reboot) leaves its cloud session running. `watch.release_session` is the one place that ends it; the next attempt's watcher already calls it. This task has the reap path start it too, so a session whose issue is never redispatched is also stopped. The reap never waits on the stop message or the branch removals (network calls): it starts a detached `watch --release-only` process for the session and returns.

**Files:**
- Modify: `src/charlie_work/cloud_session/watch.py` (`--release-only`, `--expect-session`, `--expect-attempt`, `--repo-root`, `--log-file`), `src/charlie_work/cloud_session/state.py` (the record's lock), `src/charlie_work/cloud_worker.py` (the launcher stores the release command in the sidecar; `release_on_reap` starts it), `src/charlie_work/worker.py` (`WorkerView.reap_sidecar`, where the opencode data directory is removed)
- Create: `src/charlie_work/event_levels/cloud_session_release_started.level`
- Test: `tests/test_cloud_session_reap.py`, `tests/test_cloud_session_release.py`

- [ ] **Step 1: Write the failing test:** a `claude-cloud` `WorkerView` with a dead pid, a sidecar holding `release_argv`, and an unfinished `issue-7.cloud-state.json` in its sessions directory; patch `subprocess.Popen` to record calls; call `reap_sidecar`; assert one spawn of `release_argv` plus `--expect-session <id> --expect-attempt <n>`, windowless and without billing variables, its standard error appended to the release log, and one `cloud_session_release_started` event carrying the issue number and session id. A second test: a finished state file, or no state file → no spawn, no event. A third: a non-cloud worker → the cloud state is never read. The release process is tested by running `watch.main(["--release-only", ...])` with `ClaudeCloudRoutine.send` patched: one `send` with the recorded session id and `bootstrap.STOP_TEXT`, and the state file now `finished`.
- [ ] **Step 2: Run and see it fail.**
- [ ] **Step 3: Implement** in `reap_sidecar`, gated on `self.adapter_kind == cloud_worker.ADAPTER_KIND` (import lazily, inside a `try` that logs and swallows `Exception`: a reap must not fail because a stop could not be started): `cloud_worker.release_on_reap` loads the state; if it exists and is unfinished, it starts the sidecar's `release_argv` (the launcher stored it) through `popen_worker`, then `log_event("cloud_session_release_started", ...)`. The release process runs `watch.release_session` from `--repo-root`; only the driver's CLI `send` and the branch deletions run there, which need no token. It exits 0 once the record is finished, gone, or taken over by a newer attempt, and 8 when the stop could not be delivered.
- [ ] **Step 3b: Serialise the record.** The release process, the watcher and the next attempt's watcher all write `issue-N.cloud-state.json`; every write goes through `state.save` or `state.save_finished`, which hold `advisory_file_lock` around reading and writing only, never across a network call. `save_finished` re-reads the record under the lock and finishes it only while it still holds the session being released.
- [ ] **Step 4: Create the level file:**

```
info
# A reaped claude-cloud watcher's session was handed to a detached release process (stop message plus prompt/outcome branch removal).
```

- [ ] **Step 5: Run** the new file plus `tests/test_instrumentation_event_kind_registry.py`. Expected: all pass.
- [ ] **Step 6: Commit.** `feat(cloud): stop the cloud session when its watcher is reaped`.

---

### Task 8: Doctor probe and docs

**Files:**
- Modify: `src/charlie_work/doctor.py` (`_probe_adapter`), `docs/RUNBOOK.md` (a `claude-cloud` section beside the other harness sections; three rows in the Tripwires table), `docs/ARCHITECTURE.md` ("Adapter boundary": it lists four adapters; list all of them), `CONTEXT.md` (terms **Watcher**, **Prompt branch**, **Outcome branch**), `docs/WORKFLOWS.md` (the cloud worker flow), `docs/design/2026-12-11-cloud-execution.md` (Status `built`; move the Spec section of this plan into it)
- Test: extend the doctor's existing probe test

- [ ] **Step 1: Failing doctor test:** with `claude-cloud` anywhere in `config.worker.chain`, the doctor reports a check named `claude cloud CLI probe` that passes when `claude --version` succeeds, and a second check named `claude cloud billing` that fails with the message `ANTHROPIC_API_KEY or ANTHROPIC_AUTH_TOKEN is set in the daemon environment; cloud sessions must run on the subscription login` when either variable is present in the daemon's environment.
  A third check, `claude cloud task`: fails with `cloud.trigger_id is empty: claude-cloud is inactive for this repo` when it is empty (a warning, not an error, if the doctor has levels: an empty trigger is a valid "not set up" state); otherwise fails with `cloud.fire_token_env is empty` or, when set, runs `<launch_prefix> <python> -c "import os, sys; sys.exit(0 if os.environ.get(NAME) else 1)"` and fails with `the fire token variable NAME does not reach the watcher` on a non-zero exit. The check never prints, logs or fires the token: a real fire would start a session.
- [ ] **Step 2: Implement** `_probe_cloud(add, repo_root, config)` on the pattern of `_probe_opencode`, and call it when the active adapter is `claude-cloud` or any chain entry is.
- [ ] **Step 3: Write the RUNBOOK section.** It must cover: what the watcher is; the three log markers and what each means; where the session URL is (the state file and the first log lines); how to stop a session by hand (`claude -p "<stop text>" --cloud <id>`); the kill switch (`cloud.enabled: false`); the per-repo setup from Task 0 (create the task, clear its connectors, Sonnet model, stored prompt `bootstrap.TASK_PROMPT`, generate its token, store it in the secret store, set `cloud.trigger_id`, `cloud.fire_token_env` and `cloud.launch_prefix` in the repo's own config layer); that regenerating a task's token revokes the old one; the documented fire caps (30 an hour per task, 100 an hour per account); and these Tripwires rows:

| Signal | Meaning | Action |
|---|---|---|
| `CLOUD_UNAVAILABLE` on every launch | the token was regenerated or the task deleted (401/404), the fire cap was hit (429), or the endpoint changed (it is labelled experimental) | run the doctor; read the fire response in the watcher log; regenerate and re-store the token, or recreate the task and update `cloud.trigger_id` |
| `CLOUD_OUTCOME_INVALID` more than once in ten sessions | sessions are not following the protocol | read one session's transcript at its URL; tighten `bootstrap._PROTOCOL` |
| `fleet-prompt/*` or `fleet-outcome/*` branches older than a day | a watcher died without being reaped | `charlie doctor`; delete the branches; check the reap path |

- [ ] **Step 4: Run** the doctor tests and the docs-lint tests the repo has (search `tests/` for `RUNBOOK`). Commit: `docs(cloud): runbook, architecture and doctor probe for cloud workers`.

---

### Task 9: Pilot, then widen on signals

No operator gate: each step proceeds on the signal named.

- [ ] **Step 1: Land Tasks 1 to 8** as one PR per task (or one PR if the repo's review flow prefers), each through the repo's normal review and merge queue. The harness is inert until a role chain names it.
- [ ] **Step 2: Put `claude-cloud` first in the pilot repo's worker chain only**, in that repo's own config layer, keeping the current chain as its fallbacks (`role_chain.MAX_FALLBACKS` is 3; if the chain is already full, drop the last fallback for the pilot). The model is the task's (Sonnet, set when the task was made); the chain entry's model is not used. Set `cloud.trigger_id`, `cloud.fire_token_env` and `cloud.launch_prefix` in the same config layer. Run `charlie doctor`. Expected: all three cloud checks pass.
- [ ] **Step 3: Watch the first ten cloud dispatches.** Pre-set thresholds, all read from the event log and the PR list:
  - at least 8 of 10 end in an opened PR without a human touching them;
  - no `CLOUD_OUTCOME_INVALID`;
  - every start failure is followed by a `role_fallback_selected` event and a local launch for the same issue;
  - the first host CI run on cloud-authored PRs passes at a rate no more than 10 points below the last 20 locally authored PRs in the same repo;
  - no `fleet-prompt/*` or `fleet-outcome/*` branch outlives its watcher by more than one daemon pass.
  - Watched, not a threshold: `CLOUD_SESSION_TIMEOUT` events. A cluster of them points at a usage limit hit inside the session (the open unknown), which holds a cloud slot for `max_session_minutes`; record it in the design doc if seen.
- [ ] **Step 4: Decide by the numbers.** All five met → add `claude-cloud` first in the global worker chain (inert in a repo until it has a task: trigger ids are per repo, so widening to a repo needs the operator to make that repo's task and token, once per repo; list the repos that would benefit in the final report and ask once, batched), raise `cloud.max_concurrent_sessions` only as far as the subscription's limit windows allow (watch `rate_limited` deaths on the cloud entry: more than one per hour means lower it), and write Phase 2's plan. Any missed → remove the entry from the pilot chain (the kill switch), record which threshold failed and the evidence in the design doc, fix, and repeat step 3. After three failed rounds on the same threshold, stop and report to the operator with the evidence.
- [ ] **Step 5: Record the host effect.** Compare, over a comparable window before and after: test processes started by workers on the host, and antivirus CPU time. Put the numbers in the design doc. They are the input to Phase 3's priority.

---

## Self-review

- **Spec coverage:** subscription-only (driver env strip, doctor check, constraint; the fire token is a subscription token, injected into the watcher only); no caps (structural bounds only); fallback with an event (Task 5); ships on with a kill switch (Tasks 3, 6); private-only (constraint; the session label and branch names carry no secret); PR opened by the daemon, session-opened PR tolerated (design decision; no code needed because the existing no-PR and adoption paths do it); stale-session safety (attempt-scoped branches, `release_session`, Task 7); host slots (Task 6); reviewers and merge-gate CI (Phases 2 and 3, specified with entry conditions and acceptance, planned separately because both depend on Task 0's findings and Phase 1's seams).
- **Known thin spots, stated rather than hidden:** Tasks 5, 6 and 7 modify functions this plan's author mapped by signature but did not read line by line (`classify_failure`, the governor, `reap_sidecar`). Each of those tasks therefore starts with a read step and is defined by its tests; the inserted code is given where the surrounding shape was known.
- **Type consistency:** `ADAPTER_KIND`, the sidecar suffix `cloud`, the state file `issue-<n>.cloud-state.json`, the marker strings and the exit codes are each defined once (Tasks 2 and 4) and referenced by name elsewhere.
- **A design doc in flight** (`docs/design/2026-12-11-deepening-adapter-launch-phases.md`) plans to extract shared launch phases out of `launch_claude_worker`. `launch_cloud_worker` depends only on that function's public signature; if the refactor lands first, rebase Task 4 onto whatever it renames.
