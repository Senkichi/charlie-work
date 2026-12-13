# Cloud Reviewers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Fleet PR reviews run as Claude cloud sessions on the operator's subscription, so a review costs the fleet host one watcher process instead of a reviewer process and its checkout work, with automatic fall-back along the reviewer role chain whenever the cloud is unavailable.

**Architecture:** The Phase 1 watcher gets a second *session kind*. A review watcher is launched by the reviewer lane exactly as a local reviewer is (a pid, a log, a sidecar in `reviews_dir`, a detached-HEAD review checkout), publishes the review packet on a parentless prompt branch, fires the repo's cloud *review* task, waits for the session to push `fleet-review/pr-<n>-<sha8>` holding `review-decision.json`, and checks that the verdict is for the head it launched on and that the PR branch still sits there. It then prints the verdict as the fenced JSON block every local reviewer ends its log with, and exits. The daemon's existing reap (`_reap_review_verdicts` -> `record_review`) records it, so the single writer of the verdict file, its stale-head pin and its state transitions stays the code it is today. The translation from a cloud session to a fleet concept happens once, in the watcher.

**Tech Stack:** Python 3.13, stdlib only for the new code; git plumbing (`hash-object`, `mktree`, `commit-tree`, `ls-remote`, `archive`); one cloud scheduled task per repo for workers (Phase 1) and one more for reviews, each fired over HTTPS with its own token; the `claude` CLI (2.1.337 or later) on its claude.ai login, to message a running session; pytest.

## Global Constraints

- **Subscription only.** No code path may use a pay-per-use API key. Every cloud command runs with `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` removed from its environment (`cloud_session.billing.subscription_env`). The review fire token is a per-task token on the operator's subscription. Never add an API-key fallback.
- **The fire token is a secret.** It never appears in code, tests, docs, config files, logs or command lines. Config names the environment variable that holds it (`cloud.review_fire_token_env`); the variable reaches the watcher through `cloud.launch_prefix`. The variable must not be a billing variable. A repo's review trigger id and token variable name live in that repo's own config layer, never in this repo.
- **No spend or turn caps.** Do not add token, cost or turn limits. Loops are bounded structurally: the watcher's `max_session_minutes`, `max_review_dispatch_attempts`, the cloud review concurrency cap.
- **Never GitHub Actions.** Nothing in this plan moves CI or review to paid hosted runners. Merge-gate CI (Phase 3) is out of scope; it needs only Phase 1's seams and is ordered after this phase.
- **Private repos may leave the host; a public destination needs the operator.** Never start a cloud review for a repo whose visibility is public without the operator's say-so.
- **This repo is public.** Never write the name of a private sibling repo, a host or a person, or a real trigger id or token variable name, in code, tests, docs, commit messages, issues or PR text. Use `trig_XXXX`, `CLOUD_FIRE_TOKEN_<REPO>`, `CLOUD_REVIEW_FIRE_TOKEN_<REPO>` and "the pilot repo".
- **Ships on; config is the kill switch.** Once `claude-cloud` is in a reviewer chain and the repo has a review task it is active. `cloud.enabled: false`, a blank `cloud.review_trigger_id` or `cloud.max_concurrent_review_sessions: 0` stops cloud reviews. No second opt-in flag.
- **Opus is judge-only.** Workers and every implementation subagent of this plan use Sonnet-class models. The cloud *review* task is a judge: its model is the operator's choice when creating the task, and the recommendation is the model class of the local `reviewer.model`. The worker task stays Sonnet.
- **One writer of the verdict.** The watcher never calls `review_decision.record_decision` or `record_review`, and never writes a file under the fleet's PR directory. A cloud review reaches the daemon only as the fenced verdict block in the watcher's log.
- **The cloud cannot be made read-only structurally.** Locally, read-only is a detached checkout plus `--permission-mode plan`. A cloud session can push to any branch of its repo through the proxy, so "never push to the PR branch" is protocol text. The structural defences are the watcher's PR-head check (it also catches the session's own push) and the stale-head rejection. State this wherever the protocol is documented; never describe a cloud review as sandboxed.
- **Tests:** `uv run --active pytest -q --tb=short <files>`; in an isolated worktree with its own `.venv` drop `--active`. Run only the files you changed and their direct dependents; CI runs the full suite.
- **Never** `uv run`/`uv sync` in the operator's main checkout of this repo; work in a worktree. Never bypass git hooks. Commit format `<type>(<scope>): <subject>`, subject at most 72 characters, no attribution lines.
- **Comments** describe the code as it is: no history, no "now", no issue numbers as narration. A change that falsifies a comment or docstring fixes it in the same change.
- Line numbers below are from branch `session/cloud-execution` at `0f1073008`. Locate by symbol name; the numbers are a hint.

---

## Spec

Entry condition and acceptance, verbatim from [`docs/design/2026-12-11-cloud-execution.md`](../design/2026-12-11-cloud-execution.md) ("Phases"):

> Phase 2 (own plan, after the pilot): cloud reviewers. Same watcher shape: the session reads the PR branch, pushes `fleet-review/pr-<n>-<sha8>` holding `review-decision.json`, and the watcher hands it to `review_decision.record_decision`. Entry condition: Phase 1's pilot signals are green. Acceptance: a cloud review produces the same verdict file a local reviewer does, a stale-head verdict is rejected, and reviewer fallback works through the reviewer role chain.

### Decisions this plan makes

| # | Question | Decision |
|---|---|---|
| 1 | Reuse or copy | Reuse. One `SessionKind` seam (`cloud_session/kinds.py`) selects branch names, outcome file, validator, protocol and completion. `launch_claude_worker`, `reap_sidecar`, `release_session`, the state record, the driver and the role chain are shared, not copied. |
| 2 | Hand-off | The watcher validates the review decision, rejects a verdict whose head is not the head it launched on or the PR's current head, and prints the fenced block local reviewers print. The daemon's `record_review` writes the verdict file. See "Deviations" 1. |
| 3 | One task per repo or two | **Two.** A separate review task with its own trigger id and token (`cloud.review_trigger_id`, `cloud.review_fire_token_env`). The stored prompt is the same `bootstrap.TASK_PROMPT` and the fire text is still a `fleet-prompt/` branch name (`fleet-prompt/pr-<n>-<sha8>-a<k>`), so `build_fire_text` and the stored prompt are reused unchanged and the review protocol travels in the prompt file. Reasons: the task, not the fire, holds the model, so a judge-class model for reviews needs its own task; the documented 30 fires per hour per task would bind under shared use (5 concurrent workers plus a review per PR head, with rework re-reviews); a bad review token or a review-task outage must not take workers down. The account-wide 100 fires per hour is still shared and untested; a refused fire is `CLOUD_UNAVAILABLE` and falls back, with no counter added. |
| 4 | Protocol rules for a review session | Delivered in the prompt file (`bootstrap.REVIEW_PROTOCOL`, Task 1): fetch the PR branch and check it out detached, report the head actually reviewed, push only the review branch, never push to the PR branch, post nothing. Validated by the watcher (Task 2): decision shape, reported head against the launched head, PR branch still at that head. "Never push to the PR branch" is detected after the fact, not prevented. |
| 5 | Fallback | A failed cloud review start falls back along the reviewer role chain through the same marker, ledger restriction (`cloud_unavailable`, 30 minutes) and `role_fallback_selected` event as workers, with a new reviewer-lane classification branch (Task 5). |
| 6 | Shared or own concurrency cap | **Own cap**, `cloud.max_concurrent_review_sessions` (default 3, the default of `max_concurrent_reviews`). Review sessions are short and PR-gated; workers run long. One shared number lets five long workers starve every review (PRs pile up waiting) and the reverse. Subscription limit windows are shared by all sessions whichever cap admits them, so independent caps add no usage; the shared window is watched, not capped (pilot, `rate_limited` and refused-fire rates). Cloud review sessions are excluded from the host's review caps exactly as cloud workers are excluded from the host's worker caps. |
| 7 | Reap and release | The review lane reaps through `WorkerView.reap_sidecar(reviews_dir)`, which already starts Phase 1's detached release from the sidecar's `release_argv`, pinned to session and attempt; Task 4 records `release_argv` on review sidecars, Task 7 proves the path and adds the missing event. |
| 8 | Doctor and docs | Task 8. |
| 9 | Pilot | Task 9: parity on 10 PRs by running the watcher standalone (no fleet state touched), then 10 live reviews with a forced stale head and a forced fallback. |

### Deviations from the design doc, forced by the code

1. **`record_decision` is not the hand-off point.** `review_decision.record_decision(pr_dir, payload, head_sha)` is a bare writer: it stamps `reviewed_head_sha` and writes `rounds/round-K/review-decision.json` and the flat file, and rejects nothing. Staleness is judged by the reader (`review_decision`, `stale = reviewed_head_sha is None or != current_head_sha`) and by `verdict_recording.pin_reviewed_head` inside `record_review`. A local reviewer never writes the file either: it ends its log with a fenced JSON verdict and the daemon (`orchestration/misc_review_verdicts.py::_reap_review_verdicts`) extracts it and calls `record_review`, which derives, validates, pins the head, writes the round through `write_decision_round` (the only caller of `record_decision` on this path) and moves state and labels. A watcher calling `record_decision` would bypass every one of those and make a second consumer of cloud-session knowledge write verdicts. The watcher therefore emits the block; the acceptance sentence ("the same verdict file a local reviewer does") holds because the same writer writes it.
2. **The reviewer lane has no `cloud_unavailable` handling.** Workers classify deaths through `failure_classifier.classify_failure`. The reviewer lane does not: `stalled_review_reap._detect_and_handle_stalled_reviews` classifies a dead reviewer's 2 KB log tail as throttled, not throttled, undetermined or provider error, and every other death burns a dispatch attempt (`max_review_dispatch_attempts`, then the PR escalates to a human). A failing cloud review would exhaust a PR's attempts on the same dead cloud entry with the ledger never restricting it. Task 5 adds the branch.
3. **The miss-summary comment would misreport a watcher death.** With no verdict, `_reap_dead_reviewer` calls `verdict_parsing._extract_review_session_summary`. A watcher log has no turns; its plain `cloud:` lines survive the prose fallback, so the PR would get "The automated reviewer exited before running a single turn" with watcher lines (the session URL, an echoed fire response) pasted in, once per dispatch lifecycle. Task 5 suppresses it for watcher-marker deaths.
4. **`launch_claude_worker(review=True)` corrupts the watcher's argv.** Under `review and adapter_kind != "opencode"` it applies `_sanitize_review_command_template` (appends `--permission-mode plan`) and `_apply_max_turns_pin` (appends `--max-turns N`); neither is gated on `cli_pins`. `watcher_command` ends with `--claude-command`, which takes the rest of the argv, so the stop-message CLI would be run with those flags. Task 4 gates both on `cli_pins is None`.
5. **Review caps do not exclude remote sessions, and `effective_harness_caps` reads only the worker chain.** `live_reviews`, `fleet_live_reviews` and `fleet.global_max_concurrent_reviews` count every live review sidecar; remote exclusion (`live_session_count.host_live_count`) is applied on the worker side only. The reviewer lane never calls `reselect_within_harness_caps`. Task 6.
6. **Review sidecars are keyed by PR number** in `reviews_dir`. The sidecar, state record and release log use the `issue-<n>` names with `n` a PR number; the directories keep the two key spaces apart. The watcher flag `--issue` carries the PR number for reviews.
7. **The prompt branch is not single-file for reviews.** The packet (`pr.json`, `diff.patch`, files the prompt names) travels beside the prompt. `CONTEXT.md` calls the prompt branch single-file; Task 8 amends it.
8. **The review checkout is kept.** `launch_claude_worker` creates the detached review checkout and the watcher runs in it. A cloud review does not need its contents; it needs a git directory with origin. Not creating it would change `prepare_checkout` and every review checkout sweep; the cost is one `git worktree add` per review, which a local review pays too. Filed as follow-up in Task 9's report, not done here.

---

## File Structure

New, under `src/charlie_work/`:

| File | Responsibility |
|---|---|
| `cloud_session/kinds.py` | `SessionKind`, the `WORKER` and `REVIEW` instances: branch names, outcome filename |
| `cloud_session/markers.py` | the watcher's log markers and exit codes, defined once, plus `trailing_marker(log_text)` for the classifiers |
| `tests/test_cloud_session_review.py` | review-kind channel, protocol, packet and watcher tests |
| `tests/test_cloud_review_launch.py` | launcher, argv invariants, registration |
| `tests/test_cloud_review_fallback.py` | the reviewer lane's classification, ledger and role-chain fallback |
| `tests/test_cloud_review_caps.py` | review-lane host exclusion and the cloud review cap |

Modified: `cloud_session/aux_branch.py` (multi-file branch), `cloud_session/outcome.py`, `cloud_session/bootstrap.py`, `cloud_session/watch.py`, `cloud_worker.py`, `cloud_config.py`, `fleet_harness_caps.py`, `harnesses.py`, `review_launch.py`, `claude_code.py` (two gates), `failure_classifier.py` (marker source), `stalled_review_reap.py`, `orchestration/misc_review_verdicts.py`, `worker.py` (no logic change expected; Task 7 proves it), `live_session_count.py`, `host/sessions.py`, `host/fakes.py`, `dispatch_selection.py`, `review_fleet_gate.py`, `workflow.py` (`dispatch_reviews`, the reviewer selection), `doctor.py`, `doctor_cloud.py`, and docs (`RUNBOOK.md`, `WORKFLOWS.md`, `ARCHITECTURE.md`, `CONTEXT.md`, the design doc). Existing tests extended: `test_cloud_session_channel.py`, `test_cloud_session_watch.py`, `test_cloud_session_reap.py`, `test_cloud_session_release.py`, `test_cloud_harness_registration.py`, `test_cloud_worker.py`, `test_cloud_failure_classification.py`, `test_cloud_billing_variables.py`, `test_cloud_doctor_probes.py`, `test_cloud_docs.py`, `test_fleet_harness_cap.py`, `test_charlie_work_stalled_reviews.py`, `test_charlie_work_reap_review_verdicts.py`.

**Thin spots stated up front.** The prompt for a review (`prompts/review.md`, rendered by `dispatch_reviews` into `<prs>/pr-<n>/review-prompt.md`) names host-absolute packet paths (`$pr_json_path`, `$diff_path`) and may name more through its optional sections (prior-review and interdiff sections). Task 1 handles the two known paths by rewriting and ships any other packet file the prompt names; its first step renders a real prompt for a PR with a prior round to find the full set. Tasks 5 and 6 modify `stalled_review_reap.py`, `dispatch_reviews` and the review count surfaces, which this plan's author mapped by signature and by the paths read, not line by line; each starts with a read step and is defined by its tests.

---

### Task 0: Entry condition and design record

**Files:**
- Modify: `docs/design/2026-12-11-cloud-execution.md`

- [ ] **Step 1: Check the entry condition from the record, not from memory.** Read the design doc's pilot record that Phase 1's Task 9 steps 3 to 5 write. Expected: all five thresholds recorded as met, and the global worker chain either widened or held by an issue the record names. (Changed on 2026-12-13 by the session that ran the Phase 1 pilot, not by the operator; first written: "all five thresholds recorded as met and the global worker chain widened".) If any is unmet or unrecorded, stop and report "entry condition not met: <threshold>"; do not start Task 1.
- [ ] **Step 2: Add a "Phase 2: cloud reviewers" section** to the design doc recording the table of decisions and the eight deviations above (copy, then shorten; the plan stays the long form). Also correct the "Phases" bullet's hand-off clause to: "the watcher validates the decision and prints it as the fenced verdict block, and the daemon's `record_review` writes the verdict file through `record_decision`". Leave the entry condition and acceptance sentences as they are. Write no private name, host, trigger id or person.
- [ ] **Step 3: Commit:** `docs(design): record phase 2 cloud reviewer decisions`.

---

### Task 1: Review kind: branch names, packet, decision validation, protocol

**Files:**
- Create: `src/charlie_work/cloud_session/kinds.py`, `src/charlie_work/cloud_session/markers.py`
- Modify: `cloud_session/aux_branch.py`, `cloud_session/outcome.py`, `cloud_session/bootstrap.py`, `cloud_session/watch.py` (marker constants only), `failure_classifier.py` (marker source only)
- Test: `tests/test_cloud_session_review.py` (create), `tests/test_cloud_session_channel.py` (regression: worker names, `push_file_branch`)

**Interfaces — Consumes:** `aux_branch._git`, `aux_branch.push_file_branch`; `outcome.OUTCOME_FILENAME`, `PROMPT_FILENAME`; `bootstrap.build_fire_text`; `verdict_log_extraction.extract_trailing_fenced_verdict` (a test-only consumer that pins the contract).

**Interfaces — Produces:**
- `kinds.SessionKind(name: str, outcome_filename: str)` (frozen), with `prompt_branch(number: int, attempt: int, head_sha: str = "") -> str` and `outcome_branch(number: int, attempt: int, head_sha: str = "") -> str`; `kinds.WORKER`, `kinds.REVIEW`, `kinds.by_name(name: str) -> SessionKind` (raises `ValueError` for an unknown name)
  - worker: `fleet-prompt/issue-<n>-a<k>`, `fleet-outcome/issue-<n>-a<k>` (unchanged)
  - review: `fleet-prompt/pr-<n>-<sha8>-a<k>`, `fleet-review/pr-<n>-<sha8>`; `head_sha` must be 40 lowercase hex (`ValueError` otherwise). The review outcome branch carries no attempt: the verdict is a function of (PR, head), so a superseded session's verdict for the same head is as valid as the current one's, and the head check is the staleness pin.
- `aux_branch.push_files_branch(repo: Path, branch: str, files: Mapping[str, str], *, force: bool = False) -> str`; names must be flat (no `/`, tab, newline: `ValueError`); `push_file_branch` becomes a one-entry call of it
- `outcome.REVIEW_OUTCOME_FILENAME = "review-decision.json"`; `outcome.REVIEW_DECISIONS = ("approved", "request_changes", "blocked")`
- `outcome.parse_review_decision(text: str) -> dict[str, Any] | None`: the object `{"decision", "summary", "required_changes", "reviewed_head_sha"}` or `None`. Valid: a JSON object; `decision` one of `REVIEW_DECISIONS`; `summary` a string with text after `strip()`; `required_changes` absent (becomes `[]`) or a list of strings; `reviewed_head_sha` 40 lowercase hex. Nothing stricter than the local path's log extractor: the daemon's `derive_verdict` owns the rest.
- `outcome.format_verdict_block(decision: dict[str, Any]) -> str`: a fenced `json` block holding `{"decision", "summary", "required_changes"}` (no head), on one line of JSON with `ensure_ascii=True`, so no content line can begin with a fence
- `bootstrap.REVIEW_PROTOCOL`, `bootstrap.PACKET_DIR = "/tmp/fleet-packet"`, `bootstrap.build_review_prompt_file(prompt_text: str, *, pr_branch: str, head_sha: str, prompt_branch: str, outcome_branch: str, packet_paths: Mapping[str, str]) -> str` (`packet_paths` maps host path to packet file name; each host path in `prompt_text` is rewritten to `PACKET_DIR/<name>`)
- `markers`: `MARK_UNAVAILABLE`, `MARK_BRANCH_REJECTED`, `MARK_OUTCOME_INVALID`, `MARK_SESSION_TIMEOUT`, `MARK_WATCHER_ERROR`, `MARK_STOP_UNDELIVERED` (values unchanged), `MARK_REVIEW_STALE = "CLOUD_REVIEW_STALE"`, `EXIT_REVIEW_STALE = 9`, and `trailing_marker(log_text: str) -> MarkerLine | None` (`MarkerLine(marker: str, detail: str)` for the marker on the last non-empty line, line-anchored, with the text after `"<marker>: "`; else `None`); the three stale details the watcher writes after `CLOUD_REVIEW_STALE: ` are `STALE_MOVED = "pr head moved"` (the PR branch is on origin at a head other than the launched one), `STALE_ABSENT = "pr branch absent"`, and `session reviewed <sha>` (built by `stale_reviewed(sha)`; the PR branch is still at the launched head, so this is a session fault)

The review protocol (`REVIEW_PROTOCOL`, placed before a line of dashes and taking precedence over the review prompt, as `_PROTOCOL` does for workers) carries these rules; each is a line in the file, formatted with the branch names and head:
1. Extract the packet first: `git fetch origin {prompt_branch} && mkdir -p {packet_dir} && git archive FETCH_HEAD | tar -x -C {packet_dir}`. Where the task names a file on the fleet host, use the same name under `{packet_dir}` (the watcher has already rewritten the paths).
2. Review PR branch `{pr_branch}` at `git fetch origin {pr_branch} && git checkout --detach FETCH_HEAD`. Run `git rev-parse HEAD`; call the result REVIEWED. REVIEWED is expected to equal `{head_sha}`; if it does not, still report it, and do not "fix" it.
3. Read only. Never push to `{pr_branch}` or any branch except `{outcome_branch}`. Make no commit, open no pull request, post no comment: the fleet posts the verdict.
4. Where the task says to end with a fenced JSON verdict block, write the JSON object (`decision`, `summary`, `required_changes`) plus `"reviewed_head_sha": REVIEWED` to `/tmp/review-decision.json` and deliver it as the only file on `{outcome_branch}` with the same `hash-object`, `mktree`, `commit-tree` push workers use. Delivering it is the last thing you do.
5. If a step needs the fleet host's tools or GitHub credentials (`gh`, a fleet command), skip it and say in `summary` that it was skipped.
6. If you receive `{stop_text}`, stop at once and push nothing more.

- [ ] **Step 1: Find the full set of packet files a real prompt names.** Render one review prompt for a PR that has a prior round (find the renderer the packet build calls: search `src/charlie_work` for `review.md` and `pr_json_path`, and the fixtures under `tests/` for a rendered `review-prompt.md`). List every absolute path under the packet directory it contains. Write the set into the test in step 2 as the expected `packet_paths` keys. If the prompt names a file outside the packet directory, stop and report it: that is a new transport problem.
- [ ] **Step 2: Write the failing tests** in `tests/test_cloud_session_review.py`:
  ```python
  def test_review_branch_names_pin_the_head():
      sha = "a" * 40
      assert kinds.REVIEW.outcome_branch(42, 2, sha) == "fleet-review/pr-42-aaaaaaaa"
      assert kinds.REVIEW.prompt_branch(42, 2, sha) == "fleet-prompt/pr-42-aaaaaaaa-a2"
      assert bootstrap.build_fire_text(kinds.REVIEW.prompt_branch(42, 2, sha)) == "fleet-prompt/pr-42-aaaaaaaa-a2"

  def test_worker_branch_names_are_unchanged():
      assert kinds.WORKER.prompt_branch(7, 1) == "fleet-prompt/issue-7-a1"
      assert kinds.WORKER.outcome_branch(7, 1) == "fleet-outcome/issue-7-a1"

  @pytest.mark.parametrize("bad", ["", "abc", "A" * 40, "g" * 40])
  def test_review_names_refuse_a_malformed_head(bad):
      with pytest.raises(ValueError):
          kinds.REVIEW.outcome_branch(42, 1, bad)

  def test_verdict_block_survives_fences_in_the_summary_and_round_trips():
      decision = {"decision": "request_changes", "summary": "```\nbad\n```", "required_changes": ["fix a.py:3"]}
      text = "cloud: session started\n" + outcome.format_verdict_block(decision)
      assert verdict_log_extraction.extract_trailing_fenced_verdict(text) == decision
      assert text.count("```") == 2
  ```
  Also: `parse_review_decision` accepts the good object and returns `required_changes == []` when absent; returns `None` for each of: a bad `decision`, an empty or whitespace `summary`, `required_changes` holding a non-string, a 39-character head, a non-object, invalid JSON. `push_files_branch` publishes three files readable back with `read_file_branch`, is parentless, rejects a name holding `/`, and a second push without `force` is rejected as a non-fast-forward. `build_review_prompt_file` rewrites every host path from the step 1 set and leaves none in the output, formats all of `{pr_branch}`, `{head_sha}`, `{prompt_branch}`, `{outcome_branch}` and `{stop_text}`, and keeps the prompt text otherwise byte-identical. `markers.trailing_marker` returns the marker and its detail from the last non-empty line and `None` when a marker appears only earlier in the log.
- [ ] **Step 3: Run and see them fail.** `uv run --active pytest -q --tb=short tests/test_cloud_session_review.py`. Expected: collection error, `cannot import name 'kinds'`.
- [ ] **Step 4: Implement** the modules above. `markers.py` takes the six constants out of `watch.py` (`watch.py` imports them, so `watch.MARK_*` keeps working). Read how `failure_classifier.py` matches `CLOUD_UNAVAILABLE` (the `_CLOUD_UNAVAILABLE_LINE` regex near the cloud-marker detection); if it spells the literal itself, import the constant from `markers` so each marker is defined once.
- [ ] **Step 5: Run and see them pass.** `uv run --active pytest -q --tb=short tests/test_cloud_session_review.py tests/test_cloud_session_channel.py tests/test_cloud_session_watch.py tests/test_cloud_failure_classification.py`. Expected: every test written in step 2 passes (record the count in the commit body), and the 30 channel tests, the 9 watcher tests and the classification tests still pass.
- [ ] **Step 6: Lint.** `uvx ruff check src/charlie_work/cloud_session tests/test_cloud_session_review.py && uvx ruff format --check src/charlie_work/cloud_session tests/test_cloud_session_review.py`. Expected: clean.
- [ ] **Step 7: Commit:** `feat(cloud): review session kind, packet branch and decision parsing`.

---

### Task 2: The watcher in review mode

**Files:**
- Modify: `src/charlie_work/cloud_session/watch.py`
- Test: `tests/test_cloud_session_review.py` (extend), `tests/test_cloud_session_watch.py` (regression)

**Interfaces — Consumes:** Task 1 (`kinds`, `markers`, `outcome.parse_review_decision`, `outcome.format_verdict_block`, `bootstrap.build_review_prompt_file`, `aux_branch.push_files_branch`); Phase 1's `release_session`, `_stop_earlier_session`, `state.save_finished`, `aux_branch.remote_heads`, `driver.CloudDriver`.

**Interfaces — Produces:**
- `WatchConfig` gains `kind: SessionKind = kinds.WORKER`, `head_sha: str = ""`, `packet_dir: Path | None = None`. For a review, `issue_number` is the PR number and `branch` is the PR's head branch.
- CLI flags `--kind {worker,review}` (default `worker`), `--head-sha`, `--packet-dir`; `_check_arguments` requires `--head-sha` (40 hex) and `--packet-dir` for `review`, and `--local-outcome-filename` only for `worker`.
- Exit code `9` and last log line `CLOUD_REVIEW_STALE: <detail>` (one of the three `markers` details) when no verdict may be used because of the head. The detail is what lets the daemon tell a head that moved (a new packet and a new review follow) from a fault that would repeat (Task 5). Exit `0` for a review means a verdict block was printed as the last three lines of the log.
- Review-mode behaviour, in order: (1) before anything is published, `remote_heads(repo, [branch])` must show the PR branch at `head_sha`; otherwise `CLOUD_REVIEW_STALE` with `pr branch absent` or `pr head moved`, exit 9, no session started and nothing to clean up. (2) Publish the prompt branch with `push_files_branch` (the rewritten prompt as `PROMPT_FILENAME`, plus each packet file the prompt names), clear any stale review branch, fire, record the session in `issue-<n>.cloud-state.json` (the same record, keyed by the PR number in `sessions_dir`). The watcher does not push the work branch (`push_head` is worker-only). (3) Each poll lists `[branch, outcome_branch]` in the one `ls-remote` the worker loop already makes. If the PR branch is absent or not at `head_sha` before an outcome exists: send the stop message, `release_session`, `CLOUD_REVIEW_STALE` with `pr branch absent` or `pr head moved`, exit 9. (4) With an outcome: the PR branch check runs first on the same `ls-remote` snapshot (a session that pushed to the PR branch moves it, and is rejected here as `pr head moved`), then `parse_review_decision` (`None` is `CLOUD_OUTCOME_INVALID`, exit 4), then `reviewed_head_sha == head_sha` (otherwise `CLOUD_REVIEW_STALE: session reviewed <sha>`, exit 9). There is no head-settle poll: the session never pushes the PR branch. (5) On success: `save_finished`, delete both branches, print the block from `format_verdict_block` as the final output, exit 0. Timeout (6), start failure (3), branch rejected (5), watcher error (7) and undelivered stop (8) behave as for workers. No local outcome file is written; the daemon reads the log.

- [ ] **Step 1: Write the failing tests.** Use the real-git local bare remote and the fake driver the Phase 1 watcher tests use (read `tests/test_cloud_session_watch.py` for the fixtures; do not invent new ones). Each asserts the exit code, the last line of the log, and the branches left on the remote:
  1. Happy path: exit 0; `extract_trailing_fenced_verdict(log)` equals the decision without the head; `fleet-prompt/*` and `fleet-review/*` are gone; the state record is `finished`; the PR branch is untouched.
  2. The session reports another head while the PR branch is still at `head_sha`: exit 9, last line `CLOUD_REVIEW_STALE: session reviewed <sha>`, `"```" not in log`, branches deleted, record finished.
  3. The PR branch moves while the session runs (a commit is pushed to it by the test): the stop message is sent exactly once, exit 9, last line `CLOUD_REVIEW_STALE: pr head moved`, no block, record finished.
  4. The session itself pushes to the PR branch before delivering: exit 9, `pr head moved`, no block (the push moved the head).
  5. The PR branch is at another head at start: exit 9, `pr head moved`; absent at start: exit 9, `pr branch absent`; in both `driver.start` is never called. The PR branch deleted while the session runs: `pr branch absent`.
  6. A decision with `decision: "maybe"`: exit 4, `CLOUD_OUTCOME_INVALID`, no block.
  7. No outcome by the deadline: exit 6, no block, stop sent.
  8. The fire is refused: exit 3, `CLOUD_UNAVAILABLE` is the last line, no branch left behind.
  9. The published prompt file contains no host packet path and the prompt branch holds the packet files the test fixture's prompt names.
  10. `--release-only` on a review record (PR number as `--issue`) stops its session and deletes both recorded branches.
  11. A worker run, unchanged: the Phase 1 watcher tests all pass (they are the regression for the kind seam).
- [ ] **Step 2: Run and see them fail.** `uv run --active pytest -q --tb=short tests/test_cloud_session_review.py`. Expected: Task 1's tests pass and the ten new watcher tests fail, `WatchConfig` has no `kind`.
- [ ] **Step 3: Implement.** Replace the four hard-coded names in `run` (`prompt_branch`, `outcome_branch`, `OUTCOME_FILENAME`, the `issue-<n>-a<k>` suffix) with the kind's methods, move the worker completion (`decide` and its head-settle polls, `fast_forward`, `_write_local_outcome`) behind a worker-completion function untouched, and add the review completion beside it. `run` branches on `cfg.kind` only at start (what to publish) and completion (what to check); the poll, deadline, stop, release and state code is shared.
- [ ] **Step 4: Run and see them pass.** `uv run --active pytest -q --tb=short tests/test_cloud_session_review.py tests/test_cloud_session_watch.py tests/test_cloud_session_release.py`. Expected: all pass (the ten new watcher tests, Task 1's tests, the 9 Phase 1 watcher tests and the release tests, unchanged).
- [ ] **Step 5: Lint and commit:** `uvx ruff check src/charlie_work/cloud_session tests/test_cloud_session_review.py`; `feat(cloud): watcher review mode with stale-head rejection`.

---

### Task 3: Review task config and role-scoped caps

**Files:**
- Modify: `src/charlie_work/cloud_config.py`, `src/charlie_work/fleet_harness_caps.py`; `config.py` only if the `cloud:` section needs registration for new fields (read first)
- Test: `tests/test_cloud_billing_variables.py`, `tests/test_fleet_harness_cap.py`, `tests/test_cloud_config.py` if it exists, else extend the nearest test of `CloudConfig` (search `tests/` for `CloudConfig(`)

**Interfaces — Produces:**
- `CloudConfig.review_trigger_id: str = ""`, `review_fire_token_env: str = ""`, `max_concurrent_review_sessions: int = 3` (non-negative integer, 0 allowed). `__post_init__` rejects a billing variable name for `review_fire_token_env`, as it does for `fire_token_env`.
- `fleet_harness_caps.effective_harness_caps(config: OrchestratorConfig, *, role: Literal["worker", "reviewer"] = "worker") -> Mapping[str, int]`. `worker` is unchanged. `reviewer` returns, for each remote harness in `config.reviewer.chain`, `0` when `cloud.enabled` is false or `cloud.review_trigger_id` is blank, else `cloud.max_concurrent_review_sessions`. It never reads `fleet.max_concurrent_sessions_by_harness` (that map governs worker sessions). A non-remote harness is absent from the result.

- [ ] **Step 1: Read** `CloudConfig.__post_init__`, how `config.py` loads the `cloud:` section (one import, one field in Phase 1; check whether unknown or new keys need listing anywhere), and the existing `effective_harness_caps` body and its tests.
- [ ] **Step 2: Write the failing tests:** a billing variable (any case) in `review_fire_token_env` raises; defaults are `""`, `""`, `3`; a negative cap raises; `effective_harness_caps(cfg, role="reviewer")` is `{}` with no remote harness in the reviewer chain, `{"claude-cloud": 0}` with `cloud.enabled` false or a blank review trigger, `{"claude-cloud": 3}` configured, `{"claude-cloud": 1}` with the cap set to 1; the worker role result is identical to the previous behaviour for the same config (regression: a worker chain with the cloud harness and a blank *worker* trigger is still `0`, and a set `review_trigger_id` does not raise it); a YAML round trip of the `cloud:` section with the three new keys loads them.
- [ ] **Step 3: Run and see them fail**, implement, run and see them pass: `uv run --active pytest -q --tb=short tests/test_cloud_billing_variables.py tests/test_fleet_harness_cap.py`. Expected: all pass; report the counts.
- [ ] **Step 4: Check the ledger label** the reviewer chain needs. The recommended reviewer chain entry is `{harness: claude-cloud, model: cloud-review}`: the quota ledger is keyed by `(harness, model)` and fleet-scoped, so a distinct label keeps a review-task outage from restricting workers and the reverse. Verify that `config.py`'s role-entry validation (`role_entries(REVIEWER_HARNESSES, allow_effort=True)` and the `requires_model=False` handling) accepts a non-empty model for `claude-cloud`, and that nothing derives a model flag from it for a cloud launch. If it rejects, change the validator the narrowest way (a remote harness may carry a label) and add the test. Record the label in the RUNBOOK in Task 8.
- [ ] **Step 5: Commit:** `feat(cloud): review task config and role-scoped harness caps`.

---

### Task 4: Register `claude-cloud` as a reviewer and launch it

**Files:**
- Modify: `src/charlie_work/harnesses.py`, `review_launch.py`, `cloud_worker.py`, `claude_code.py`
- Test: `tests/test_cloud_review_launch.py` (create), `tests/test_cloud_harness_registration.py`, `tests/test_cloud_worker.py`

**Interfaces — Consumes:** Task 2's CLI flags; `cloud_worker.watcher_command`, `_record_release_command`, `launch_claude_worker`; `review_launch._REVIEW_LAUNCHERS` (the import-time assertion `set(_REVIEW_LAUNCHERS) == REVIEWER_HARNESSES`); `host/launch.py::RealReviewLauncher.launch`.

**Interfaces — Produces:**
- `harnesses.HARNESS_REGISTRY["claude-cloud"]` becomes `review=True` (still `worker=True`, `remote=True`); `REVIEWER_HARNESSES` and `REVIEWER_ADAPTER_KINDS` therefore include it, so every review sweep keyed on them sees cloud sidecars.
- `cloud_worker.watcher_command(sessions_dir, repo_root, config, kind=kinds.WORKER, *, head_sha="", packet_dir=None)`: for `review`, the template adds `--kind review --head-sha <sha> --packet-dir <dir>`, uses `cloud.review_trigger_id` and `cloud.review_fire_token_env`, omits `--local-outcome-filename`, and keeps `--claude-command` last. Every value is escaped with `_literal`.
- `cloud_worker.launch_cloud_reviewer(pr_number: int, branch: str, prompt_text: str, *, head_sha: str, repo_root: Path, reviews_dir: Path, review_checkouts: Path | None, legacy_review_checkouts: Path | None, packet_dir: Path, worker_env: dict[str, str] | None, config: OrchestratorConfig | None) -> ClaudeWorkerRecord`: calls `launch_claude_worker(..., sessions_dir=reviews_dir, review=True, head_sha=head_sha, adapter_kind=ADAPTER_KIND, cli_pins=lambda command: command, env_filter=subscription_env)`, and on success records the release command in the sidecar (`_record_release_command(reviews_dir, ...)`). Never raises.
- `review_launch._launch_review_claude_cloud(...)`: the keyword-only signature every `_launch_review_*` shares; it passes `packet_dir=Path(prompt_path).parent`, and ignores `model_override`, `resolved_review_effort` and `max_turns_override` because a cloud review's model is the task's and its bound is `cloud.max_session_minutes`.
- `claude_code.launch_claude_worker`: both `if review and adapter_kind != "opencode":` gates (the one before `_sanitize_review_command_template` and the one before `_apply_max_turns_pin`) become `if review and cli_pins is None:`. `grep -rn "cli_pins=" src/charlie_work` finds exactly two passers outside `claude_code.py`: `opencode_worker.py` (so its behaviour is unchanged) and `cloud_worker.py`. The `api` adapter delegates to `launch_claude_worker` without `cli_pins`, so an api review keeps `--permission-mode plan` and the turn pin. Re-run the grep as part of step 4, before changing the gates; if a third passer exists, keep the opencode clause and add `adapter_kind != ADAPTER_KIND` instead.

- [ ] **Step 1: Write the failing tests** in `tests/test_cloud_review_launch.py`:
  ```python
  def test_review_launch_leaves_the_watcher_argv_alone(tmp_path, monkeypatch):
      seen = {}
      monkeypatch.setattr(claude_code, "popen_worker", lambda argv, **kw: seen.setdefault("argv", argv) and _FakeProc())
      cloud_worker.launch_cloud_reviewer(42, "feature/x", "review it", head_sha="a" * 40, **_launch_kwargs(tmp_path))
      argv = list(seen["argv"])
      assert "--permission-mode" not in argv and "--max-turns" not in argv
      assert argv[argv.index("--claude-command") + 1:] == ["claude"]
      assert argv[argv.index("--kind") + 1] == "review"
      assert argv[argv.index("--head-sha") + 1] == "a" * 40
  ```
  (adapt the `popen_worker` seam and the kwargs helper to the fixtures `tests/test_cloud_worker.py` already uses). Also: the watcher argv carries `review_trigger_id` and the review token variable name and never the worker's; with a blank review trigger the launcher returns a record with `.error` set and starts nothing; the sidecar `issue-<pr>.cloud.json` lands in `reviews_dir` with `release_argv` and `adapter_kind == "claude-cloud"`; no billing variable reaches the child environment even when `worker_env` carries one; `_REVIEW_LAUNCHERS` and `REVIEWER_HARNESSES` agree (import succeeds); a local review launch (`claude-code`) and an `api` review launch each still get `--permission-mode plan` and `--max-turns` (regressions; the read-only posture is a hard-pinned invariant); an opencode review launch is unchanged (regression, in its existing test file); `harnesses.REVIEWER_ADAPTER_KINDS` contains `claude-cloud`; the `reviewer.harness` and a `reviewer.fallbacks` entry of `claude-cloud` validate in config.
- [ ] **Step 2: Run and see them fail.** `uv run --active pytest -q --tb=short tests/test_cloud_review_launch.py`.
- [ ] **Step 3: Enumerate every consumer of `REVIEWER_HARNESSES` and `REVIEWER_ADAPTER_KINDS`** (`grep -rn "REVIEWER_HARNESSES\|REVIEWER_ADAPTER_KINDS" src/`) and read each: flipping the flag changes what they accept. List in the commit body any that assumed a local process (a pid-liveness probe is fine: the watcher is the pid). Fix any that cannot work for a remote harness; add a test for each fix.
- [ ] **Step 4: Implement**, then run `uv run --active pytest -q --tb=short tests/test_cloud_review_launch.py tests/test_cloud_harness_registration.py tests/test_cloud_worker.py tests/test_cloud_hook_launchers.py`. Expected: all pass; report the counts.
- [ ] **Step 5: Lint and commit:** `feat(cloud): launch fleet reviews as cloud sessions`.

---

### Task 5: A failing cloud review moves the reviewer chain on

**Files:**
- Modify: `src/charlie_work/stalled_review_reap.py`, `src/charlie_work/orchestration/misc_review_verdicts.py`, `src/charlie_work/cloud_session/markers.py` (consumer only)
- Test: `tests/test_cloud_review_fallback.py` (create), `tests/test_charlie_work_stalled_reviews.py`, `tests/test_charlie_work_reap_review_verdicts.py`, `tests/test_cloud_failure_classification.py`

**Interfaces — Consumes:** `markers.trailing_marker`; `adapter_fate_profile.profile_for(adapter_kind).cloud_marker_detection` (the profile flag that makes a log's watcher marker meaningful, so the review lane keys on the profile and never on the harness name); `role_quota_ledger.record_view(..., reason=...)`, `RESTRICTING_FAILURE_KINDS` (already includes `cloud_unavailable`), `failure_classifier.CLOUD_UNAVAILABLE_COOLDOWN`; `role_selection.resolve_reviewer`.

**Behaviour to add:**
- `_ThrottleClassification` gains `CLOUD_UNAVAILABLE` and `CLOUD_STALE_HEAD`, assigned only when the dead reviewer's adapter profile has `cloud_marker_detection` and `markers.trailing_marker(log_text)` names `CLOUD_UNAVAILABLE`, or `CLOUD_REVIEW_STALE` with the detail `pr head moved` (the other stale details are below). Provider-limit text still wins over the marker, as in the worker classifier.
- `CLOUD_UNAVAILABLE`: record a ledger restriction on the reviewer's `(harness, model)` for `CLOUD_UNAVAILABLE_COOLDOWN` with `reason="cloud_unavailable"` (`_ledger_record` -> `role_quota_ledger.record_view`); roll the dispatch claim back and decrement `review_dispatch_attempt_count` (the attempt did not reach a review); emit the existing `review_dispatch_stalled` event with `reason="cloud_unavailable"`; remove the review checkout; `w.reap_sidecar(reviews_dir)`. It does **not** arm the repo-wide `reviewer_quota` (`_set_reviewer_quota_exhausted_with_backoff`): that backoff would hold back the local fallback too.
- `CLOUD_STALE_HEAD`: assigned only for the detail `pr head moved`. Roll the claim back and decrement the attempt count, emit the same event with `reason="cloud_review_stale"`, no ledger record, remove the checkout, reap; the packet for the new head is built by the normal pass and the PR is re-reviewed on it. The free rollback is safe only because a moved head means a new review of new content, so it is bounded by a per-PR streak, `review_cloud_stale_streak` in the PR state: it increments on each such death and resets when a verdict is recorded for the PR. Past `max_review_dispatch_attempts` the streak's deaths take the generic failed path below, so a session that keeps pushing to the PR branch ends in the ordinary human escalation.
- Any other `CLOUD_REVIEW_STALE` detail (`pr branch absent`, `session reviewed <sha>`) does not change the PR's head, so a rollback for free would redispatch the same failure forever: it takes the generic failed path (attempt burned, `review_dispatch_failed`, escalation at the cap), with no ledger record and no comment.
- `_reap_dead_reviewer` skips the miss-summary block (`_extract_review_session_summary`, the PR or issue comment, `review_miss_summary_posted`) for a dead reviewer whose profile has `cloud_marker_detection` and whose log ends in a watcher marker. It returns as for the no-comment path and leaves the sidecar for the stalled sweep (the existing comment says the sidecar is kept on purpose for classification).

- [ ] **Step 1: Read** `stalled_review_reap._detect_and_handle_stalled_reviews` from its dead-reviewer classification (`_ThrottleClassification`, the 2 KB tail match, lines ~492-575) through the THROTTLED branch (~576-744) and the generic failed branch (~914-950); `_reap_dead_reviewer` in `orchestration/misc_review_verdicts.py` (~121-471); and `failure_classifier.py`'s cloud-marker detection (~410-445, ~579-582). Write down, in the commit body, where the new branch sits relative to the throttle and provider-error branches.
- [ ] **Step 2: Write the failing tests** (`tests/test_cloud_review_fallback.py`, with the fixtures `tests/test_charlie_work_stalled_reviews.py` uses for a dead reviewer and its sweep):
  ```python
  def test_cloud_unavailable_death_falls_back_without_burning_an_attempt(env):
      env.dead_cloud_reviewer(pr=42, log_tail="cloud: fire refused\nCLOUD_UNAVAILABLE: fire returned 401\n")
      env.run_review_sweeps()
      assert env.pr_state(42)["review_dispatch_attempt_count"] == 0
      assert env.pr_state(42).get("review_dispatch_status") != "review_dispatch_failed"
      assert env.ledger_restricted("claude-cloud", "cloud-review", reason="cloud_unavailable")
      assert not env.reviewer_quota_armed()
      assert env.comments_on(42) == []
      assert not env.sidecar_exists(42)
  ```
  Also: the next pass's `resolve_reviewer` selects the next chain entry (a local `claude-code`) and emits `role_fallback_selected`; after the 30-minute cooldown the cloud entry is selected again; a worker `cloud_unavailable` on `("claude-cloud", "")` does not restrict the review entry (distinct label) and the reverse; `CLOUD_REVIEW_STALE: pr head moved` death: attempt not burned, `review_cloud_stale_streak` incremented, no ledger record, no comment, checkout and sidecar removed, status back to pending; the same death with the streak already at `max_review_dispatch_attempts` burns an attempt; a recorded verdict resets the streak; `CLOUD_REVIEW_STALE: pr branch absent` and `CLOUD_REVIEW_STALE: session reviewed <sha>` deaths each burn an attempt, leave the streak alone, record nothing in the ledger and post no comment, and after `max_review_dispatch_attempts` of them the PR escalates (an absent branch cannot redispatch forever); a log whose provider-limit text precedes a `CLOUD_UNAVAILABLE` line classifies as throttled (the marker does not override it); a marker earlier than the last line (not trailing) is ignored and the death takes the generic path; a `claude-code` reviewer log containing the literal text `CLOUD_UNAVAILABLE:` is not classified (profile flag off); the miss-summary comment is not posted for a watcher death and still is for a `claude-code` death with the same shape (regression); a cloud watcher that exits 0 with a block is recorded through `_reap_review_verdicts` with `verdict_source="log"` and `verdict_provenance="fresh_llm_review"`, and the verdict file the round writes has the keys a local reviewer's has (decision, summary, `reviewed_head_sha`, `verdict_provenance`, `verdict_source`).
- [ ] **Step 3: Run and see them fail.** `uv run --active pytest -q --tb=short tests/test_cloud_review_fallback.py`. Expected: the tests fail on the missing classification.
- [ ] **Step 4: Implement.** Put the detection in one helper used by both the sweep and `_reap_dead_reviewer`, so the two cannot disagree on what a watcher death is.
- [ ] **Step 5: Run and see them pass.** `uv run --active pytest -q --tb=short tests/test_cloud_review_fallback.py tests/test_charlie_work_stalled_reviews.py tests/test_charlie_work_reap_review_verdicts.py tests/test_stalled_review_reap_split.py tests/test_stalled_review_reap_write_gate.py tests/test_cloud_failure_classification.py`. Expected: all pass; report the counts.
- [ ] **Step 6: Lint and commit:** `fix(review): classify cloud review deaths and fall back along the chain`.

---

### Task 6: Cloud reviews use their own cap, not the host's

**Files:**
- Modify: `src/charlie_work/live_session_count.py`, `host/sessions.py`, `host/fakes.py`, `dispatch_selection.py`, `review_fleet_gate.py`, `workflow.py` (`dispatch_reviews`), `worker_launch_gate.py` only if its lock helper is shared
- Test: `tests/test_cloud_review_caps.py` (create), `tests/test_fleet_harness_cap.py`

**Interfaces — Consumes:** `fleet_harness_caps.effective_harness_caps(config, role="reviewer")`; `live_session_count.host_live_count`, `harnesses.remote_adapter_kinds()`; `role_selection.reselect_within_harness_caps(selection, free_slots)`; the by-kind surface the worker lane already has (`host.sessions.fleet_live_workers_with_adapter_kinds`).

**Behaviour to add:**
- The host's review caps count host sessions only: `max_local_review_processes` and `max_concurrent_reviews` (via `host.sessions.live_reviews` in `dispatch_selection._select_review_dispatch_candidates` and `_apply_local_review_cap`), and `fleet.global_max_concurrent_reviews` (via `fleet_live_reviews` -> `fleet_registry.count_fleet_live_reviews` in `review_fleet_gate.read_fleet_review_cap`) subtract live review sidecars of remote adapter kinds with `host_live_count`. A by-kind review count mirrors `fleet_live_workers_with_adapter_kinds`.
- In `dispatch_reviews`, after the reviewer entry is resolved and before the launch loop: when `effective_harness_caps(config, role="reviewer")` is non-empty, compute the free slots of each capped harness (cap minus fleet-wide live remote review sessions of that kind), run `reselect_within_harness_caps` so a full cloud entry falls through to the next unrestricted, unfull entry exactly as a quota restriction does, and clamp the number of PRs launched this pass to the free slots of the entry that is selected. If every entry is full or restricted, launch nothing this pass; the PRs wait, with no throttle window implied. `resolve_reviewer` returns `(selection, role_cfg)` and the launch loop uses that harness and `role_cfg` for every PR, so a reselected entry must also re-derive `role_cfg` (`role_selection.reviewer_config_for`), the harness handed to `host.launch.launch`, and the entry stamped on each launched sidecar by `after_review_launch(reviews_dir, write_gate, role_sel, launched_prs)`; otherwise a PR would launch on one harness with another's config and a wrong `role_entry`, and the ledger would restrict the wrong key.
- The reviewer lane takes the fleet launch lock when a reviewer harness cap exists, even with `fleet.global_max_concurrent_reviews` at 0, for the reason the worker lane does (the count is cross-repo accounting; see the `cap = 1` branch in `worker_launch_gate`'s lock helper). The lock stays unneeded with no caps.

- [ ] **Step 1: Read** `dispatch_selection._select_review_dispatch_candidates` (~635-780), `review_fleet_gate.read_fleet_review_cap`, `fleet_registry.count_fleet_live_reviews` (~494), `live_session_count.count_live_sessions` and `host_live_count` (~136-262), `host/sessions.py` (~20-70), the reviewer-selection and launch loop in `dispatch_reviews` (from `role_selection.resolve_reviewer` to the `host.launch.launch` call), and where the review lane acquires the fleet lock (issue #2084 in `worker_launch_gate`'s helper). Name the exact line where the free-slot clamp goes.
- [ ] **Step 2: Write the failing tests** (`tests/test_cloud_review_caps.py`):
  1. With 2 cloud review sidecars live and `max_local_review_processes: 2`, the host review cap still has 2 free slots (before the change it has 0).
  2. The same for `max_concurrent_reviews` and for `global_max_concurrent_reviews` across two registered repos.
  3. Chain `[claude-cloud, claude-code]`, review cap 3, 3 live cloud reviews: the pass selects `claude-code`; with 2 live it launches at most 1 PR on the cloud entry and the rest wait; with a chain of one cloud entry and the cloud full it launches nothing and records no throttle window.
  3b. After a reselection from the full cloud entry to `claude-code`, the harness passed to the launcher, the `role_cfg` it receives and each launched sidecar's `role_entry` all equal the reselected entry (not the entry `resolve_reviewer` first returned); with the cloud entry selected, they all equal the cloud entry.
  4. Cap 0 (blank review trigger) with the cloud entry first: `claude-code` is selected, with no event other than the ordinary skip.
  5. A restricted cloud entry (ledger) falls through as before (regression).
  6. The lock is taken when only a reviewer harness cap exists and is not taken when there is none.
  7. A repo with no cloud entry in its reviewer chain behaves exactly as before (regression: the existing review dispatch tests pass unmodified).
- [ ] **Step 3: Run and see them fail**, implement, run and see them pass: `uv run --active pytest -q --tb=short tests/test_cloud_review_caps.py tests/test_fleet_harness_cap.py tests/test_cloud_session_caps.py`, plus the dispatch-selection and fleet-review-gate test files the grep for `read_fleet_review_cap` and `_apply_local_review_cap` in `tests/` finds. Expected: all pass; report the counts.
- [ ] **Step 4: Lint and commit:** `feat(cloud): cloud reviews use their own concurrency cap`.

---

### Task 7: Reaping a dead review watcher lets the session go

**Files:**
- Modify: the call sites of `reap_sidecar(reviews_dir` (`stalled_review_reap.py`, `orchestration/misc_review_verdicts.py`, `worker.py::_reap_review_sidecar`), only to thread `state_dir`
- Test: `tests/test_cloud_session_reap.py`, `tests/test_cloud_session_release.py`

**Why this task is small.** `WorkerView.reap_sidecar(sessions_dir, ...)` already reads the profile's sidecar path for `sessions_dir` and, for `adapter_kind == cloud_worker.ADAPTER_KIND`, calls `cloud_worker.release_on_reap(sidecar, sessions_dir, issue_number, state_dir=...)`, which loads `issue-<n>.cloud-state.json` from the directory it is given, reads `release_argv` from the sidecar, appends `--expect-session` and `--expect-attempt`, and starts the detached release. Called with `reviews_dir` and a review sidecar that Task 4 gave a `release_argv`, it already releases a review session pinned to session and attempt; `release_session` deletes the branches the record names, whatever the kind. The work here is to prove that, and to close the one gap: the review lane's calls pass no `state_dir`, so `cloud_session_release_started` is not emitted for a review.

- [ ] **Step 1: Write the tests first** (they may pass at once; if the first two do, that is the finding, report it):
  1. A dead review watcher whose record is unfinished: `reap_sidecar(reviews_dir)` starts one detached release whose argv ends `--expect-session <id> --expect-attempt <k>`, with `--issue <pr>` and `--sessions-dir <reviews_dir>`, logging to `issue-<pr>.cloud-release.log` in `reviews_dir`.
  2. A finished record, a missing record, a sidecar without `release_argv`, and a record without a session id each start nothing and raise nothing.
  3. A worker sidecar for issue 42 in `sessions_dir` and a review sidecar for PR 42 in `reviews_dir` do not interfere: reaping one never reads or finishes the other's record.
  4. The release process run against a review record (the Task 2 test 10 path) pinned to an older attempt leaves a newer attempt's record alone.
  5. Every review-lane reap emits `cloud_session_release_started` with the PR number when it starts a release.
  6. A guard test: no source file calls `.reap_sidecar(reviews_dir` without passing `state_dir` (a parse of `src/charlie_work` for the call shape, so a new review-lane call site cannot silently lose the event).
- [ ] **Step 2: Run them.** `uv run --active pytest -q --tb=short tests/test_cloud_session_reap.py tests/test_cloud_session_release.py`. Expect failures for 5 and 6 only.
- [ ] **Step 3: Audit the ways a review sidecar is removed.** `grep -rn "unlink" src/charlie_work/stalled_review_reap.py src/charlie_work/worker.py src/charlie_work/orchestration/misc_review_verdicts.py src/charlie_work/orchestration/reconcile.py` for a sidecar removed without `reap_sidecar`; each is a leak of a running session. Route each through `reap_sidecar`, with a test.
- [ ] **Step 4: Thread `state_dir`** at the review-lane call sites the guard test finds (the 8 in `stalled_review_reap.py`, those in `misc_review_verdicts.py` and `worker.py`); `state_dir` is the directory the `event-consumer` log call in `release_on_reap` already takes. The event's `issue_number` key holds the PR number for a review; leave the key (`event_levels/cloud_session_release_started.level` and its audit-only consumer comment are unchanged) and say so in the helper's docstring.
- [ ] **Step 5: Run and see them pass**, plus `tests/test_charlie_work_stalled_reviews.py`: all pass; report counts. Commit: `fix(cloud): release a dead review watcher's session and emit the event`.

---

### Task 8: Doctor probe and docs

**Files:**
- Modify: `src/charlie_work/doctor.py`, `src/charlie_work/doctor_cloud.py`; `docs/RUNBOOK.md` ("Cloud workers (`claude-cloud`)" -> add "Cloud reviewers"), `docs/WORKFLOWS.md` ("(e) claude-cloud worker harness" and its `cloud:` section), `docs/ARCHITECTURE.md` (the `claude-cloud` bullet, which says "Worker-only"), `CONTEXT.md` (Watcher, Prompt branch, Outcome branch; add **Review branch**), the design doc (mark Phase 2 built when the pilot passes, in Task 9)
- Test: `tests/test_cloud_doctor_probes.py`, `tests/test_cloud_docs.py`

**Behaviour:**
- `doctor._probe_adapter`: the tail check that probes a cloud fallback today (`adapter != CLOUD_HARNESS and any(e.harness == CLOUD_HARNESS for e in config.worker.chain)`) covers `(*config.worker.chain, *config.reviewer.chain)`, as the opencode check beside it already does. The probes run once per doctor run, not once per chain.
- `doctor_cloud`: when `claude-cloud` is in the reviewer chain, an added check `claude cloud review task`: blank `cloud.review_trigger_id` is a warning (the valid "not set up" state, with the reviews skipping the cloud entry); a blank `cloud.review_fire_token_env`, or a variable that does not reach a process started through `cloud.launch_prefix` (exit code only, never a fire, never the value), is a failure; a billing variable in the daemon's environment is already covered by `claude cloud billing`.
- Docs: RUNBOOK gains per-repo setup of the second task (no schedule, the repo as its only source, the default environment, a judge-class model, only the tools the review prompt needs, connectors cleared, the stored prompt `bootstrap.TASK_PROMPT`; its own token under a name such as `CLOUD_REVIEW_FIRE_TOKEN_<REPO>`, never in config or a log); the config keys; the reviewer chain example with the `cloud-review` label and why it exists; the marker `CLOUD_REVIEW_STALE` and exit 9 in the marker table; "When a cloud review is unavailable" (the fall-back, the 30-minute cooldown, no attempt burned, no PR comment); the read-only caveat in plain words; the review caps and that cloud reviews do not count against the host's review caps; the kill switches. WORKFLOWS and ARCHITECTURE describe the review flow in the same shape as the worker flow.

- [ ] **Step 1: Read** `doctor_cloud.py` (`_probe_cloud`, `_check_cloud_task`) and `tests/test_cloud_doctor_probes.py` and `tests/test_cloud_docs.py` (what do they pin: marker names, exit codes, section headings?).
- [ ] **Step 2: Write the failing tests:** reviewer-chain-only `claude-cloud` triggers the cloud probes; both chains name it and the probes run once; blank review trigger is a warning and not a failure; a blank review token variable name fails; the review token variable not reaching the launch prefix fails; the docs test finds `CLOUD_REVIEW_STALE`, exit `9`, `cloud.review_trigger_id` and `cloud.max_concurrent_review_sessions` in the RUNBOOK and that no billing variable name is presented as usable.
- [ ] **Step 3: Run and see them fail**, implement and write the docs, run and see them pass: `uv run --active pytest -q --tb=short tests/test_cloud_doctor_probes.py tests/test_cloud_docs.py`. Expected: all pass; report counts.
- [ ] **Step 4: Run the repo's private-slug and comment checks** the pre-commit and CI hooks run on docs and source (the commit hooks do; fix what they report, never bypass).
- [ ] **Step 5: Commit:** `docs(cloud): cloud reviewers runbook and doctor probe`.

---

### Task 9: Pilot, then widen on signals

No operator gate: each step proceeds on the signal named. The pilot repo is the one that piloted workers; its review task and token are the operator's one-time setup, listed in the final report as the single batched ask.

- [ ] **Step 1: Land Tasks 0 to 8** as one PR per task through the repo's normal review and merge queue. The harness is inert in a repo until its reviewer chain names it and its config sets `review_trigger_id`.
- [ ] **Step 2: Create the pilot repo's review task and token** (the operator's setup from the RUNBOOK; the plan cannot do it). Put `cloud.review_trigger_id` (`trig_XXXX`), `cloud.review_fire_token_env` (`CLOUD_REVIEW_FIRE_TOKEN_<REPO>`) and the launch prefix in that repo's own config layer. Run `charlie doctor --adapter-probe` with `claude-cloud` in the reviewer chain. Expected: the cloud checks pass, including `claude cloud review task`.
- [ ] **Step 3: Parity run, with no fleet state touched.** Run the watcher by hand (`python -P -m charlie_work.cloud_session.watch --kind review ...`, with a scratch `--sessions-dir` outside the repo's state and the existing `<prs>/pr-<n>/` packet as `--packet-dir`) on 10 open PRs that have a recorded local verdict at a head that has not moved. If fewer than 10 qualify, add PRs as they appear; do not lower 10. It prints the block to stdout and records nothing. Compare each printed decision with the local `review-decision.json` for that head. Pre-set thresholds:
  - at least 8 of 10 have the same `decision`;
  - at most 1 of 10 is a cloud `approved` where the local verdict was `request_changes` or `blocked` (the dangerous direction: toward merging);
  - for the pairs where both request changes, the median Jaccard overlap of the file paths named in `required_changes` (the tokens matching `[\w./-]+\.\w+`) is at least 0.5; this is a set overlap, not a byte comparison, since rounds, timestamps and wording differ;
  - all 10 runs exit 0 with a parseable block (no `CLOUD_OUTCOME_INVALID`).
- [ ] **Step 4: Put `claude-cloud` first in the pilot repo's reviewer chain only**, labelled `cloud-review`, with the current reviewer as its fallback (`role_chain.MAX_FALLBACKS` is 3), and watch the next 10 reviews. Pre-set thresholds, read from the event log, the verdict files and the PR list:
  - 10 of 10 end in a recorded verdict through the daemon's own reap, with `verdict_source="log"` and `verdict_provenance="fresh_llm_review"` and no human touching them; each verdict file has the keys a local reviewer's has;
  - **stale head rejected:** at least one `CLOUD_REVIEW_STALE` death, with no verdict recorded, `review_dispatch_attempt_count` unchanged and the PR re-reviewed on its new head. Natural if one occurs within 3 days; otherwise forced on a throwaway draft PR in the pilot repo by pushing a commit to its branch while its cloud review runs;
  - **fallback exercised:** at least one `CLOUD_UNAVAILABLE` death followed by `role_fallback_selected`, a ledger restriction of about 30 minutes on `(claude-cloud, cloud-review)`, a completed local review of the same PR, no PR comment saying the reviewer "exited before running a single turn", no `reviewer_quota` armed, no worker restricted. Forced if it does not happen naturally, by pointing `cloud.review_fire_token_env` at a variable holding a deliberately invalid token for one pass, then restoring it;
  - no leaks: one daemon pass after the last review, `git ls-remote origin 'refs/heads/fleet-prompt/*' 'refs/heads/fleet-review/*'` is empty, and no `issue-<pr>.cloud-state.json` in `reviews_dir` is unfinished without a live sidecar;
  - host: zero local `claude` reviewer processes started for cloud-reviewed PRs, and every review checkout removed within one daemon pass of the verdict;
  - fire refusals (HTTP 429) at most 1 per hour.
  - Watched, not thresholds: `CLOUD_SESSION_TIMEOUT` events (a cluster points at a usage limit hit inside the session, the open unknown, which holds a cloud review slot for `max_session_minutes`); the worker task's fire count against 30 per hour while reviews run (the shared account window, the 100 per hour figure); and the median wall time from review dispatch to recorded verdict against the local median.
- [ ] **Step 5: Decide by the numbers.** Step 3 and step 4 all met: add `claude-cloud` (label `cloud-review`) first in the global reviewer chain (inert in a repo until it has a review task and token, so widening to a repo needs the operator once per repo: list the repos that would benefit in the final report and ask once, batched); raise `cloud.max_concurrent_review_sessions` only as far as the refusal rate allows (more than 1 refused fire per hour means lower it); mark Phase 2 built in the design doc. Any missed: remove the entry from the pilot chain (the kill switch), record the failed threshold and the evidence in the design doc, fix, and repeat the failed step. After three failed rounds on the same threshold, stop and report to the operator with the evidence.
  - Before changing the global chain, check "inert" against the code: Phase 1's same claim for the worker chain did not hold around the launch (#3805). Find what reads the reviewer chain's first entry as if it could launch, and hold the change behind an issue if anything does.
- [ ] **Step 6: Record the host effect.** Over comparable windows before and after: review-lane processes started on the host, CPU seconds of reviewer sessions, and antivirus CPU time. Put the numbers in the design doc. They are the input to Phase 3's priority. File the follow-up issue for Deviation 8 (a watcher-only review launch that skips the review checkout) with the measured cost of the checkout.

---

## Self-review

- **Spec coverage:** reuse not copy (one `SessionKind` seam; the launch, reap, release, state, driver and role chain are shared: Tasks 1, 2, 4, 7); hand-off to the one existing writer, with stale-head rejection at three layers (the watcher's pre-start, mid-poll and post-outcome checks; the session-reported head; the daemon's `pin_reviewed_head`): Tasks 2 and 5; one task or two (two, with reasons and the unchanged stored prompt): Spec table and Task 8; protocol rules and how each is delivered and validated: Task 1 (delivered in the prompt file; validated by the PR-head check, the head comparison and `parse_review_decision`; read-only is the one rule that is detection, not prevention, stated in Global Constraints); fallback through the classifier and the ledger with no attempt burned for an unavailable cloud or a moved head, and an attempt burned (so the loop is bounded and ends in the ordinary escalation) for an absent PR branch, a session fault or a head that keeps moving under the session: Task 5; caps (own cap, host exclusion, `effective_harness_caps` role): Tasks 3 and 6; reap and release: Task 7; doctor and docs: Task 8; pilot with numeric thresholds, a forced stale head, a forced fallback, leak and host checks: Task 9; subscription-only, no GitHub Actions, Opus judge-only, ships on, public-repo hygiene: Global Constraints.
- **Known thin spots, stated rather than hidden:** (1) Tasks 5 and 6 modify `stalled_review_reap.py`, `dispatch_reviews` and the review count paths that this plan's author read selectively; each starts with a read step and is defined by its tests, and the free-slot clamp's exact line is for Task 6 step 1 to name. (2) The review prompt's optional sections may name host paths beyond `$pr_json_path` and `$diff_path`; Task 1 step 1 finds them from a real render and stops if one is outside the packet directory. (3) The daemon pins the verdict to the packet's head at reap time (`_read_packet_head_oid`), not to the head the cloud session reports; the watcher's own check is what ties the verdict to the launched head, and a packet rebuilt between the watcher's exit and the reap is caught by `head_moved_during_build` as for a local review. (4) A cloud session's read-only posture is prompt text plus after-the-fact detection; a session that pushes to the PR branch and then delivers a decision is rejected, but the push has happened. If the pilot sees one, tighten the review task's tool set and record it; do not describe the cloud review as sandboxed. (5) Whether a plan-limit refusal shows as a non-200 fire or a started-then-refused session is the design doc's open question; a session that starts and is refused is bounded by `max_session_minutes` and shows as `CLOUD_SESSION_TIMEOUT`, which this plan watches and does not classify as `cloud_unavailable`. (6) The cloud review's model is whatever the operator set on the review task; the plan recommends the local reviewer's class and cannot verify it from the fleet host.
- **Type consistency:** `SessionKind` names and branch templates, `REVIEW_OUTCOME_FILENAME`, the six markers plus `CLOUD_REVIEW_STALE`, exit `9`, `PACKET_DIR` and the ledger label `cloud-review` are each defined once (Tasks 1 and 3) and referenced by name elsewhere. The PR number occupies the `issue_number` slot of the sidecar, state record, release log, watcher flag and `cloud_session_release_started` payload for reviews; Task 7 and Task 8 say so.
- **Ordering:** Phase 3 (merge-gate CI) depends on Phase 1's seams only and is not blocked by this phase; it is ordered after it so the same pilot repo is not asked to move two cloud lanes at once.
