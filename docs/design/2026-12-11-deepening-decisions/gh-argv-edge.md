# Open decisions: gh-argv edge

Part of the [decision register](README.md). Design: [`../2026-12-11-deepening-gh-argv-edge.md`](../2026-12-11-deepening-gh-argv-edge.md).

Status on 2026-12-11: the Operator approved the recommendation on every entry in this file, so each "Recommendation" line is the decision. The defect issues for the entries listed in section 2 of the README are filed. The text below is as written at review time, so a mention of a drafted issue means the issue now named on the entry's Unblocks line.

The design (`docs/design/2026-12-11-deepening-gh-argv-edge.md`) retires `GitHubLike.run(argv, ...)`, the last untyped member of the GitHub client. Over 15 steps, callers move to typed operations on new sub-protocols (WorkflowRuns, Lookups, Listings, Diagnostics), ci_fleet gets a dedicated edge client, and then the closed argv table and `run` are deleted. Three defects in today's code were confirmed with failing tests along the way. Sixteen decisions follow: the doc's 11 open questions, 4 added decisions, and 1 decision that a drafted issue waits on.

### GH-Q1. Which client charlie-work hands to ci_fleet
**Decide:** ci_fleet's `GitHubClient` protocol is the single method `run(args, *, json_output, allow_failure)`. Once `run` leaves `GitHubLike`, decide which object charlie-work hands to ci_fleet.

**Today:** ci_fleet's protocol is "Deliberately one method" (`.venv/lib/python3.13/site-packages/ci_fleet/github.py:47-57`), and charlie-work hands its own client to it at about 16 sites. Some sites pass `ctx.gh`, which can be a LocalFileGitHub whose `run` raises for every argv (`src/charlie_work/local_issues.py:565-576`). Three construct `GitHub(...)` directly (`src/charlie_work/fleet_dispatch.py:706`, `:951`, `src/charlie_work/runners_provision_allocate_command.py:283`). Every argv ci_fleet sends is an `["api", PATH]` GET, except two token-mint POSTs (`ci_fleet/runners.py:528`, `:1490`).

**Options:** (a) an edge client behind an accessor that accepts only the shapes ci_fleet sends, so `run` can leave every business-logic surface; (b) keep a narrowed `run` on concrete `GitHub` only, which leaves the `ctx.gh` sites needing their own type handling and the argv grammar on the main class; (c) change ci_fleet's protocol first, the cleanest end state, but it puts a cross-repo PyPI (Python Package Index) release on the critical path (ADR-0002, architecture decision record 0002).

**Recommendation:** (a), with the accessor named `ci_fleet_client()` (GH-Q8) and in the two shapes from GH-A1. Leave (c) as an optional later ci_fleet change. Make step 7's AST (abstract syntax tree) census of hand-off sites a permanent hard test, not a one-time grep. Confidence: high.

**Why:** ci_fleet sends only one GET shape and two fixed POST routes, so an allowlist client covers the whole contract. ci_fleet stays unchanged and no allocation logic moves, so ADR-0002 holds. The cost is one new src module plus one accessor on GitHubLike, LocalFileGitHub and the fake. About 60 tests patch `charlie_work.fleet_dispatch.GitHub` with a MagicMock (for example `tests/test_fleet_dispatch_allocation.py:70`), and its `ci_fleet_client().run` answers anything, so only the census and the seam test catch a missed hand-off.

**Best case against:** A free function `ci_fleet_client(gh)` would add no member to GitHubLike and leave LocalFileGitHub's budget and the fake untouched. It loses because it needs isinstance dispatch on concrete classes, and it cannot let the fake hand back a scripted client for the seam test.

**Gates:** step 7, and therefore step 15. Step 1's ci_fleet argv pins are written against the chosen option.

**If wrong:** reverting to (b) is a small revert, and a missed hand-off site raises AttributeError in the allocation pass on the next Fleet pass rather than failing silently.

**Only you know:** whether a ci_fleet release is planned soon that could carry a typed protocol anyway, which would make (c) cheap.

### GH-Q2. Whether refusing ci_fleet's runner token mints is intended
**Decide:** ci_fleet mints runner registration and remove tokens through the client charlie-work hands it, and charlie-work's argv table refuses both POSTs. Decide whether that refusal is intended or a defect to fix.

**Today:** `legacy_argv._rest_row` returns None for any flag (`src/charlie_work/github_transport/legacy_argv.py:131-132`), so `run_legacy` raises `unsupported argv for GitHub.run` before the guard (`src/charlie_work/github_capabilities/legacy_run.py:47-49`). This was reproduced for both mints, with zero requests sent. On scale-down, ci_fleet stops the listener (`ci_fleet/runners.py:760-764`) before it mints (`:767-770`), so the runner is left stopped but still registered. Nothing catches the error, either in `_run_fleet_autoscale_prologue` (`src/charlie_work/fleet_dispatch.py:997-1033`) or at its call site (`:1981`). It is reached only with `runners.fleet_autoscale_prologue` (`src/charlie_work/config.py:2487`) and `runner_scaling.enabled` both on (both default off), or through `charlie runners provision` and `scale-down`.

**Options:** (a) intended: document that runner_scaling through charlie-work cannot provision, and refuse cleanly (at config load, or as a failure value) instead of raising; (b) defect: accept exactly the two token-mint routes as guarded mutations (suppressed under dry-run, never retried after send), and only on provisioning paths.

**Recommendation:** (b). File it now, fixed by the provisioning-only client from GH-A1. Add one acceptance line: the mint response is not cached, logged or written to events. Step 1 pins today's refusal with a test that names the issue, not as intended behaviour. Confidence: high.

**Why:** `README.md:264` says runner_scaling "mints tokens". `tests/test_charlie_work_github_writes.py:179-208` pins a no-retry-after-send rule for exactly these two routes (#919), which only makes sense if they are sent. Today's failure is worse than a clean refusal because the listener is already stopped when the mint raises. The cost is one more accepted shape and a deliberate edit to step 1's characterization. Once the fix is enabled, the full scale-down path (stop, mint, `config.cmd remove`, delete directory) runs for real.

**Best case against:** `tests/test_charlie_work_github_writes.py:149` names this exact remove-token argv as one that must have no row, the table is deliberately fail-closed, and CLAUDE.md treats minting as ci_fleet's job. That pin still holds under (b), because the legacy table keeps refusing and only the edge client accepts the routes.

**Gates:** the shape of step 7 and what step 1 pins. The fix is independent of steps 1 to 6 (GH-A2).

**If wrong:** removing the two routes reverses it, and allocation stays read-only under GH-A1 either way.

**Only you know:** whether any repo has runner_scaling or the autoscale prologue on, or whether you run `charlie runners provision` or `scale-down` by hand. If none ever do, the defect is latent and its priority drops, but the answer stands.

**Unblocks:** `ci-fleet-token-mint-refused` (filed as issue 3352). Its Change adds the rows to the shared argv table, so it must be rewritten for a provisioning-only client if GH-A1 (b) is chosen.

### GH-Q3. Keep the gh-shaped GitHubRunResult as the value convention
**Decide:** Accept that `GitHubRunResult` and its gh-shaped rendering (`to_run_result`, `expect_ok`, `expect_json`, synthetic return codes) stay, and that retiring them becomes a separate candidate.

**Today:** `GitHubRunResult` is a frozen dataclass with ok and error fields (`src/charlie_work/github_capabilities/_base.py:61-75`). It is rendered at `src/charlie_work/github_capabilities/_outcome.py:104`, `:164` and `:172`. There are 23 `isinstance(..., GitHubRunResult)` checks in 12 src modules outside github_capabilities, and the design makes it the value convention for its new operations.

**Options:** (a) accept, so this design removes only the argv edge; (b) reject and also replace GitHubRunResult with a typed failure value, which touches every capability and collides with GH-Q4.

**Recommendation:** (a). Record "retire the gh-shaped GitHubRunResult" as a separate candidate in the survey index, and state it in step 15's ADR addendum. Confidence: high.

**Why:** Keeping the type leaves call sites' `.ok` and `.error` checks unchanged, which is what keeps each step small. The isinstance checks also fail closed against a MagicMock. The cost is that gh vocabulary (returncode, stdout, stderr) is written into about a dozen new members, and each one needs a synthetic returncode.

**Best case against:** Widening now avoids writing that debt into brand-new code, which is cheaper than a second pass over the same members later.

**Gates:** no step. It confirms the end state in section 4 and goes into step 15's ADR addendum.

**If wrong:** low; the new members already centralize construction, so a later retirement is no harder.

### GH-Q4. Per-operation error conventions or one failure type
**Decide:** Should each new operation keep its call sites' error convention (value, none or rows, declared per operation), or should the design introduce one uniform failure value type?

**Today:** The design declares three conventions: value (`GitHubRunResult`), none (None on failure) and rows (raise `GitHubError`, so `[]` means zero). `PassDeadlineExceeded` is a BaseException (`src/charlie_work/pass_deadline.py:67`) and propagates through all three. CONTEXT.md has no term for a GitHub failure value.

**Options:** (a) keep per-site conventions, declared in docstrings and in one conventions table that drives a contract test across GitHub, LocalFileGitHub and the fake; (b) one uniform failure type, which needs a CONTEXT.md term and an ADR and converts every call site to a new check.

**Recommendation:** (a). In the contract test, add a check that a MagicMock or None answer counts as failure for value and rows members, and name the none members as the fail-open convention in their docstrings. Confidence: medium.

**Why:** The rows convention keeps Reconcile's "never treat an unreadable listing as empty" property by raising. Value sites that check `isinstance(r, GitHubRunResult) and r.ok` (for example `src/charlie_work/worktree_pr_lanes.py:105`) fail closed against stale doubles. A uniform type would touch every new member and its callers. The cost is three conventions to remember, and the none convention fails open against a MagicMock exactly as a union type would.

**Best case against:** The fail-open objection to a union type applies equally to the none convention being kept. A uniform type with a positive success check (`isinstance(r, Ok)`) would fail closed everywhere.

**Gates:** step 3 (the conventions table) and the docstrings of every member in steps 4 to 13. Decide before step 3.

**If wrong:** moderate; switching later touches every new member and caller again, but the table makes the inventory mechanical.

### GH-Q5. ADR-0006 addendum plus a new edge-client ADR
**Decide:** Record the removal of `run`, and the end of Track 2's "GitHub.run is the sole interception point" rule, as an addendum to ADR-0006, as a new ADR, or split between the two.

**Today:** ADR-0006's only relevant lines say the FakeGitHub seam is unchanged (line 18) and name the legacy shim's capability `gh <noun> <verb>` (line 19). The "sole interception point" rule lives in the Track 2 design doc (`docs/design/2026-09-03-github-class-mikado-graph-and-protocol-segmentation.md:198-206`), not in an ADR. No ADR in `docs/adr/` has an addendum yet.

**Options:** (a) addendum only, with the edge client included; (b) one new ADR covering both; (c) split: a dated addendum to ADR-0006 for the removal of `run` and the spend-label naming, plus a new short ADR for the edge client.

**Recommendation:** (c). Also add a superseding note to Track 2 section 3.3 and a one-line pointer from ADR-0002's consequences to the new ADR. Take the next free ADR number when it lands, because the git-probes design also proposes ADR-0011. Confidence: medium.

**Why:** Removing `run` follows from ADR-0006's existing decision. The edge client is a new, security-relevant rule on a foreign contract (which client may mint tokens), and readers of ADR-0002 must be able to find it. The cost is one extra short file and the repo's first addendum precedent.

**Best case against:** A dated consequence on ADR-0002 would put the edge-client rule where readers of the ci_fleet boundary already look, without a new file. That loses because ADR-0002 is about why the package was extracted, not about the client contract.

**Gates:** the new ADR lands with step 7 (or with the GH-Q2 fix if that lands first), and the addendum lands with step 15. Neither blocks steps 1 to 6.

**If wrong:** documentation only, easily restructured.

### GH-Q6. Approve three behaviour changes in steps 6, 9, 13
**Decide:** Approve three named behaviour changes: (i) step 6 moves main_ci_reclaim's Workflow run listing to RunListRead; (ii) step 9 makes worktree PR (pull request) reads decline per worktree, instead of raising out of `clean_worktrees`, when the repo slug cannot be resolved; (iii) step 13 changes doctor --live field-list rows from eight (some "skipped", some raw error text) to ten rows with field names.

**Today:** (i) `src/charlie_work/main_ci_reclaim.py:351-358` always sends per_page=30, because its only caller (`src/charlie_work/orchestration/state_pr_capability_lanes.py:109-113`) never passes max_runs_scanned. RunListRead adds `exclude_pull_requests=true` and renames keys (id to databaseId, head_sha to headSha, created_at to createdAt; `src/charlie_work/github_transport/json_read.py:231-245`, `:285-297`). (ii) Today's raise is a confirmed defect (GH-A3). (iii) doctor probes eight lists and matches six error phrases (`src/charlie_work/doctor.py:1146-1273`). `field_list_probes` covers ten constants with number:0 probes (`src/charlie_work/github_capabilities/_field_probes.py:50-98`), and `probe_verdict` has three non-valid outcomes: unavailable, inconclusive and rejected (`:117-145`).

**Options:** (a) approve all three as written; (b) approve (i) and (ii), and approve (iii) only with a rule for how non-valid probe verdicts render; (c) decline one or more, since each is its own step (declining (ii) means step 9 keeps raising).

**Recommendation:** (b). In doctor, any probe whose verdict is not valid renders as a failing row (ok=False), and only rejected gets the field-error wording. The rule lives in doctor's rendering only and leaves `probe_verdict` and the startup check unchanged. Step 13 must not rename the separate "gh field lists" local-backend row (`src/charlie_work/doctor.py:1812`, pinned at `tests/test_doctor_local_backend.py:252`). Confidence: high.

**Why:** (i) is effectively wire-neutral, since the limit is fixed at 30 and `exclude_pull_requests` does not filter push runs. Its real risk is the key rename: a slip would make reclaim silently skip every run, so step 6's tests must pin it. (ii) turns a sweep abort into a fail-closed skip per worktree. (iii) removes two discovery probes and the phrase matching; it would fail open only if a non-valid verdict rendered softer than today's ok=False. No runbook or repo doc outside the design docs quotes the old wording.

**Best case against:** This amends the original condition, which covered only unavailable. An inconclusive verdict (an unrecognized adapter defect or an unclassified HTTP (Hypertext Transfer Protocol) error) rendered as anything but failing would let doctor --live go green on a probe it could not read. `probe_verdict` must not turn skip or inconclusive into startup errors (#1833, `src/charlie_work/github_capabilities/transport.py:374-390`), so the rule cannot live there.

**Gates:** (i) gates step 6 only, (ii) step 9 only (or GH-A3), and (iii) step 13 only.

**If wrong:** each is a single-PR revert. The worst case, a non-valid verdict rendered as a pass, reports green while GitHub is down.

**Only you know:** whether any notes, dashboards or alert rules outside the repo match on doctor's "gh field list:" row text.

**Unblocks:** `json-read-allow-failure-raises` (filed as issue 3341) (it delivers part (ii) ahead of step 9).

### GH-Q7. Give LocalFileGitHub the new members through null mixins
**Decide:** Should LocalFileGitHub get the new members through null mixins (one per new sub-protocol), or as in-class one-liners with its attachment budget raised to about 69?

**Today:** LocalFileGitHub's budget entry is at 55: baseline 48, bumped in-class to 52 for #2540 and to 55 for #3116. The budget counts lexical members per ClassDef (`src/charlie_work/attachment_contracts/model.py:43-44`). The mirror tests use `hasattr` and `getattr` (`tests/test_local_issues.py:87-110`), so inherited members count against nothing and still satisfy the mirror.

**Options:** (a) null mixins in local_no_remote.py, each mirroring exactly one sub-protocol (WorkflowRuns, Lookups, Listings, Diagnostics, edge client), with one bump to 56 in step 11 that is returned in step 15; (b) in-class one-liners, which are easiest to read but raise the budget to about 69 and empty the bump trail of meaning.

**Recommendation:** (a). Each mixin holds only null answers. Cite `src/charlie_work/attachment_contracts/redirect.py:169` in the PR as the sanctioned pattern. Confidence: high.

**Why:** A null mixin per sub-protocol is the real "no remote" implementation of that protocol, reusable and testable on its own. The budget tool's own redirect scaffold tells authors to "Compose <Class> into <identity> (delegation or mixin) rather than adding <member> to it directly". The cost is MRO (method resolution order) indirection across five mixins, and reviewers must check that no mixin grows real logic.

**Best case against:** Both earlier bumps were taken in-class because LocalFileGitHub is "protocol-mechanically required to mirror every member". Mixins break that precedent and can read as moving members out of sight to stay under the fence.

**Gates:** step 3 (local_no_remote.py) and the LocalFileGitHub side of steps 4 to 13.

**If wrong:** low; folding mixin members back into the class is mechanical.

### GH-Q8. Add Workflow run and Edge client to CONTEXT.md
**Decide:** Decide which of "Workflow run", "Listing" and "Edge client" enter CONTEXT.md, and what the edge-client accessor is called.

**Today:** CONTEXT.md reserves Adapter (lines 76-78) and Host port (80-82), and defines Fleet as the layer that runs Repo passes (168-170). "Run" already means several things in this codebase. The design names the accessor `fleet_client()` (design doc lines 303-304), which collides with Fleet, but it names the module `ci_fleet_client.py` and the class `CiFleetClient` (lines 200, 306-308).

**Options:** (a) add all three terms; (b) add Workflow run and Edge client, not Listing; (c) add none.

**Recommendation:** (b). The Edge client entry says to avoid Adapter, Host port and fleet client. Put the "not snapshot" note in listings.py's module docstring. Rename the accessor to `ci_fleet_client()`. Confidence: medium.

**Why:** Workflow run removes a real ambiguity that appears in operator-visible event names. Edge client needs a name because the reserved terms are exactly what the design reached for. Listing is internal to github_capabilities, so a docstring reaches the only people at risk. The rename costs nothing before step 7 and matches the module and class names.

**Best case against:** Without a Listing entry, the next author may call it a snapshot again, the term CONTEXT.md uses for the Review packet. Edge client names one class with one consumer, which is thin for a glossary term.

**Gates:** before step 4 (first use of Workflow run in names) and step 7 (accessor name).

**If wrong:** glossary text is cheap to change, but renaming the accessor after step 7 touches every hand-off site again.

### GH-Q9. Ship OpScript fake scripting inside step 3
**Decide:** Should `OpScript` (scripted answers for named operations on the shared fake) ship in step 3, scoped to the new operations, or land first as a general FakeGitHub scripting issue?

**Today:** Neither the survey index nor any sibling 2026-12-11 design lists a FakeGitHub scripting candidate. `tests/_fakes_github.py` is 779 lines, near its 800-line fence, so the design puts OpScript in `tests/_fakes_github_ops.py`, which step 3 creates.

**Options:** (a) ship it in step 3, scoped to the new operations; (b) do a general scripting issue first, which expands into roughly 300 FakeGitHub subclasses that the design leaves alone.

**Recommendation:** (a), with a docstring naming it as the seed for any later general FakeGitHub scripting. Confidence: medium.

**Why:** Step 3 needs it immediately, and no other candidate is written down to wait for. `tests/_fake_transport.make_github` scripts answers at the wire and does not help business-logic tests at the GitHubLike seam, which ADR-0006 line 18 keeps on FakeGitHub. The cost is that a later general design may pick a different API (application programming interface) and have to migrate the few new tests.

**Best case against:** make_github already scripts answers and most capability tests use it. OpScript adds a second scripting idiom next to roughly 300 FakeGitHub subclasses, and a later general design may not keep it.

**Gates:** step 3 and every later step's tests. Decide before step 3.

**If wrong:** low; OpScript is test-only and confined to new tests.

**Only you know:** whether a FakeGitHub scripting candidate exists outside the repo, as an issue or a note, that this should wait for.

### GH-Q10. Janitor gate external-API arm once run is gone
**Decide:** The Janitor gate's external-API heuristic has an arm for `<x>.run(["api", ...])`, and after step 15 no charlie-work src code spells that. Delete the arm, replace it with a Request arm, or keep it and add a Request arm.

**Today:** `_check_external_api_fixtures` warns, and never blocks, on added product lines that call an external API without live-payload evidence (`src/charlie_work/janitor.py:835-893`, regexes at `:78-113`, pinned at `tests/test_janitor_external_api.py:20-37`). It reviews PRs in every managed repo, so the arm still matches other repos' diffs. src already has 43 `RestRequest(` and `RestRequest.of(` constructions that no arm detects, and GraphQL requests are only built as `GraphQLRequest.of(` (`src/charlie_work/github_transport/json_read.py:82`, `:164`).

**Options:** (a) delete the arm after step 15, which narrows detection for other managed repos; (b) replace it with a Request arm, with the same loss; (c) keep it and add a separate Request arm, at the cost of more warnings.

**Recommendation:** (c), as its own small issue before step 4. The new arm matches `RestRequest`, `RestRequest.of`, `GraphQLRequest.of`, `JsonRead`, `RunListRead` and `CliRequest` in product files. The issue states that a verbatim move is cleared by naming the source line in the PR body. Confidence: medium.

**Why:** Deleting saves nothing. The capability-layer PRs this design creates are exactly the ones the gate cannot see today. The cost is more warnings on capability PRs, including on moved but unchanged routes, cleared by a docs link, a `gh api` transcript or a source-line reference.

**Best case against:** This amends the original arm, which named only `RestRequest` and a bare `GraphQLRequest`. That arm would miss step 6 (built on RunListRead) and the design's JsonRead and CliRequest members, and warning on every verbatim move would train authors to ignore it.

**Gates:** none; best landed before step 4.

**If wrong:** low; it is warning-only and a one-PR revert.

**Only you know:** whether any managed repo other than charlie-work has product code that calls `.run(["api", ...])`. If none does and none ever will, deleting is harmless, though keeping is free.

### GH-Q11. Schedule a first tranche, not all 15 steps
**Decide:** Schedule all 15 steps now, or schedule a first tranche and decide steps 8 to 15 after it lands.

**Today:** Steps 1 to 3 are pins and scaffolding, 4 to 6 convert the Workflow run callers, and 7 adds the edge client. Steps 8 to 15 convert lookups, listings, discussion and doctor, retarget about 65 test sites, and delete the edge. The only ratchet today is `ROW_COUNT = 5` (`tests/test_github_transport_legacy_argv.py:23`), which counts translated row shapes, not call sites. The call-site ratchet is something step 1 creates.

**Options:** (a) all 15 steps now, committing to the heaviest test churn before any cost is seen; (b) steps 1 to 7 in doc order, which fixes the token-mint defect late; (c) a reordered tranche of 1, 2, 3, 7, then 4, 5, 6, plus standalone defect fixes, deciding 8 to 15 afterwards.

**Recommendation:** (c), filed with `Blocked by` edges and with step 1's call-site ratchet landing first. File the defect issues (GH-Q2, GH-A3, GH-A4) and the GH-Q10 janitor arm independently now. Confidence: medium.

**Why:** The tranche captures the ci_fleet seam, the token-mint defect and the run-command ladders. The benefit of steps 8 to 15 (deleting `run`) arrives only at step 15, so commit to them after the tranche shows its real cost per step. The cost is that `run` and the argv table remain meanwhile. If 8 to 15 never come, two paths to ci_fleet coexist, and scaffolding built for later steps serves only 4 to 6.

**Best case against:** An even smaller tranche (steps 1 and 7 plus the standalone defect fixes) would avoid building OpScript, the conventions table and local_no_remote for steps that may never be scheduled.

**Gates:** which issues get filed. Steps 1 to 3 can be filed under any option.

**If wrong:** low; each later step is independent, and the step 1 ratchet stops new argv callers.

**Only you know:** how much Worker capacity this candidate should take relative to the other seven designs in the survey.

### GH-A1. Read-only client for allocation, minting client for provisioning
**Decide:** If token minting is a defect (GH-Q2), does every ci_fleet hand-off get one client that accepts the two token-mint POSTs, or do allocation and observation get a read-only client while only provisioning sites get a client that can mint?

**Today:** ci_fleet's allocation path never mints. `runner_slots.py` imports only listener helpers from `runners.py` (lines 56-61), and the only callers of `provision_runner` and `scale_down_idle_runners` are re-exports in `ci_fleet/charlie_work_adapter.py:67-90`. CLAUDE.md forbids reallocation from minting a registration token, but no client enforces that.

**Options:** (a) one client at every hand-off that accepts the GET shape plus both POSTs, which is simplest but lets any future allocation change mint; (b) two distinct accessors or types, read-only for allocation and observation and minting only for provisioning and scale-down, at the cost of a second shape to hand out correctly.

**Recommendation:** (b), as two distinct accessors or types rather than a boolean flag, so that step 7's seam test can assert by type which client each site gets. Allocation and observation hand-offs (`src/charlie_work/workflow.py:2145`, `src/charlie_work/fleet_dispatch.py:344`, `:726`, `src/charlie_work/runners_pool_command.py:110`, `:214`, `:317`, `src/charlie_work/runners_provision_allocate_command.py:114`, `:289`) get the read-only client. Only `fleet_dispatch.py:997`, `:1027`, `runners_pool_command.py:271`, `:382`, `:434` and `runners_provision_allocate_command.py:195` get the minting client. Confidence: high.

**Why:** It turns the CLAUDE.md rule into something the client enforces. With one widened client, a future change inside ci_fleet's allocation code could mint through charlie-work without any charlie-work test noticing. The cost is a second accessor and a longer seam test. The drafted token-mint issue implements (a), so choosing (b) means rewriting its Change.

**Best case against:** A second shape is one more thing to hand out wrongly, and one client is simpler. The risk is also hypothetical, because ci_fleet's allocation code imports no minting function today.

**Gates:** the shape of step 7 and the GH-Q2 fix. Decide together with GH-Q1 and GH-Q2.

**If wrong:** collapsing two clients into one later is trivial, while adding the split after a mint-in-allocation incident would be late.

**Unblocks:** `ci-fleet-token-mint-refused` (filed as issue 3352).

### GH-A2. Pull the ci_fleet edge client ahead of steps 4 to 6
**Decide:** Land step 7 (the edge client plus the GH-Q2 fix) right after the step 3 scaffolding, ahead of WorkflowRuns steps 4 to 6, or land the token-mint fix standalone even earlier.

**Today:** Step 7 needs only the accessor on GitHubLike, GitHub, the no-remote client and the fake (design doc lines 529-537), and no WorkflowRuns member. It fixes a confirmed defect and lands the seam test that guards the largest risk, a missed hand-off site once `run` goes.

**Options:** (a) keep the doc order, 1 to 7, which delays the defect fix; (b) reorder to 1, 2, 3, 7, then 4, 5, 6, which fixes it earlier at no added dependency; (c) land a standalone token-mint fix before step 1 and let step 7 generalize it, which is the fastest fix but builds the client twice.

**Recommendation:** (b). If the defect must be fixed before step 3 can land, take (c) with a minimal provisioning-only client. Confidence: high.

**Why:** The defect is fixed and the seam test lands earlier, at no added dependency. The cost is that LocalFileGitHub's budget entry moves at a different point (step 3 lowers it to 54 and step 7 restores 55), which reads as churn in the bump trail.

**Best case against:** Step 2 is not a prerequisite of step 7, so 1, 3, 7 would be one step shorter. Ordering step 2 before or after step 7 makes no practical difference.

**Gates:** the `Blocked by` edges when the tranche is filed.

**If wrong:** very low; ordering only.

**Unblocks:** `ci-fleet-token-mint-refused` (filed as issue 3352) (as drafted, it is the standalone path (c), but through the shared argv table rather than a provisioning-only client).

### GH-A3. Fix the allow_failure slug-resolution raise standalone now
**Decide:** `GitHub.run(..., allow_failure=True)` raises when the repo slug cannot be resolved, against its documented never-raises contract. Fix it standalone now, or leave it to step 9.

**Today:** `run_legacy` resolves owner and name for JsonRead and RunListRead outside any try, before the allow_failure rendering (`src/charlie_work/github_capabilities/legacy_run.py:61-63`). `Transport._repo_owner_name` raises when `git remote get-url origin` fails (`src/charlie_work/github_capabilities/transport.py:445-457`), while the REST (Representational State Transfer) path turns the same failure into a value (`src/charlie_work/github_transport/guarded.py:493-506`). Neither `clean_worktrees` (`src/charlie_work/worktree.py:5547`) nor its sweep caller (`src/charlie_work/orchestration/state_maintenance.py:219`) catches it, so one bad origin aborts the whole worktree reclamation sweep. This was reproduced with a failing test.

**Options:** (a) leave it to step 9, which ties the fix to a step that may not be scheduled; (b) a standalone fix in `run_legacy` that turns only the resolver failure into a failed result, a few lines that land any time.

**Recommendation:** (b). Wrap only the `_repo_owner_name()` call and return a TransportFailure rendered as "GitHub transport defect (guard): ...", the same wording as the REST path. Keep raising when allow_failure is False. Confidence: high.

**Why:** It matches the documented contract (`src/charlie_work/worktree_pr_lanes.py:97-98`) and the "errors come back as values" invariant. Every allow_failure caller already checks `.ok`, and step 9 then becomes behaviour-neutral. The cost is that a broken origin makes every unlinked worktree log a skip on every sweep, instead of one exception. Callers using allow_failure=False also see different error text, and no test matches the old text.

**Best case against:** The trigger is a misconfiguration (a missing or unparseable origin), so the defect is latent. Step 9 already names the change, so a standalone fix duplicates planned work.

**Gates:** none; it can land any time, and turns step 9's named behaviour change into none.

**If wrong:** low; a single-function revert.

**Only you know:** whether any managed repo has ever run with a GitHub backend and a missing or non-GitHub origin remote. If never, the fix is low priority, but the answer stands.

**Unblocks:** `json-read-allow-failure-raises` (filed as issue 3341).

### GH-A4. Rewrite two vacuous run-patching protocol tests now
**Decide:** Two tests patch `GitHub.run` at class level, but the code under test no longer calls `run`, so they pass for the wrong reason. Fix them now as a test-only issue, or wait for step 14.

**Today:** In `tests/test_githublike_protocol_l06.py:230-252` the patched `run` is called zero times, and `merged_pr_list` raises only because tmp_path has no git remote, so the non-list shape check (`src/charlie_work/pull_requests.py:485-489`) is unpinned. `tests/test_githublike_protocol_l07.py:115-130` is vacuous in the same way: `close_issue` returns False because slug resolution fails, not through the patched path. `tests/test_github_merged_prs.py:100-122` sends an empty body and does not pin the shape check either.

**Options:** (a) wait for step 14, which rewrites these patches, leaving the gap open until then; (b) file a test-only issue now, at the cost of one small PR.

**Recommendation:** (b), covering both tests. Rewrite each on `make_github` with a scripted response. Acceptance: each fails if, respectively, the shape check in `merged_pr_list` or the GitHubError catch in `close_issue` is removed. Confidence: high.

**Why:** The protected behaviour is unpinned whether or not the migration proceeds, and the fix is test-only. Waiting ties a coverage gap to a step that may never be scheduled (GH-Q11). The cost is one small test PR.

**Best case against:** This amends the original scope, which fixed only the l06 test and left l07 as something to check; l07 is confirmed vacuous too. Against filing at all, `tests/test_github_merged_prs.py:100-122` might seem to cover l06, but its docstring says it "is unaffected by where the raise originates".

**Gates:** none; step 14 shrinks slightly.

**If wrong:** nothing beyond one small test PR.

### GH-D1. Doctor rows after a failed probe-target lookup
**Decide:** When `charlie doctor` cannot list a PR or an issue to probe, should the PR_VIEW_FIELDS, PR_CHECKS_FIELDS and ISSUE_VIEW_FIELDS rows become failing findings, or stay passing warnings that name the lookup failure?

**Today:** `_find_pr_number` and `_find_issue_number` catch GitHubError and return None, which their docstrings define as "no PRs exist" or "no issues exist" (`src/charlie_work/doctor.py:1155-1179`). A None target then yields `add(name, True, "skipped (no PR available to probe)", severity="warning")` (`:1219-1234`), so a failed read passes and falsely claims nothing exists. This was confirmed with a failing test, and every other failed probe in the function renders ok=False.

**Options:** (a) failing findings, passed=False with "probe failed (could not find a target to probe): <error>", which can flip the overall verdict on a transient error; (b) passing warning rows that name the lookup failure, which keeps doctor green while hiding a failed read. Under both, "no PR/issue available" appears only after a successful empty list.

**Recommendation:** (a). Confidence: medium.

**Why:** It matches the function's own convention for failed probes and GH-Q6's rule that a probe doctor could not read never shows as passing. The cost is that a transient rate limit or auth failure adds up to three failing rows, and can flip the overall verdict in a run where every other row passed. The impact is diagnostic only, never destructive.

**Best case against:** A transient failure in the target lookup, a precondition rather than a field check, turns three field rows red. Step 13 removes these rows entirely by probing with number:0, so the fix may be short-lived.

**Gates:** none; it stands alone, and step 13 supersedes it if scheduled (GH-Q11).

**If wrong:** a one-function change and a single-PR revert.

**Only you know:** whether anything you run gates on doctor's overall verdict, where three extra failing rows on a transient error would be costly.

**Unblocks:** `doctor-probe-target-failure-read-as-none` (filed as issue 3351).
