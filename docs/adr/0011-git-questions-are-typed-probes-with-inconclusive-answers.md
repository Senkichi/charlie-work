# Git questions are typed probes with inconclusive answers

Accepted 2026-12-12; implemented by the git probes series in later PRs.

Git questions about the orchestrator's own repository and its worktrees - is one commit an ancestor of another, where a ref points, how many commits a branch is ahead, what origin advertises - are typed probes in one module, `src/charlie_work/git_probes.py`. A probe answer has three values: yes, no or inconclusive. There is no git Host port: real git against a temporary repository (a bare repository on disk standing in for origin) is the substitute implementation, and faults enter through one runner field (`GitExec.run`). Nothing is registered on `host.current()`.

A probe never decides what an inconclusive answer means. Each caller keeps its own policy: `salvage_branch_reachable_from_main` fails open on purpose by returning "do not skip salvage", while the reset guard fails closed by raising `WorktreeProbeFailedError`. Using a probe result as a bare condition is a programming error and raises `TypeError`.

A push never goes through the transport's read-only retry (`run_git_with_retry` or its successor); a caller may re-attempt a push as bounded policy that re-probes the remote first, as `salvage_retry` does.

The scope stops at `supervise.py` and `ci_fleet_anchor.py`, which run git against other checkouts during self-deploy with their own timeouts.

`worktree.run_captured` survives on purpose as the worktree code's runner binding. Most of its test installs fault commands no probe serves, and a later reader must not take it for an oversight.

Test injection order is a real repository state first, the `GitExec.run` field second, and replacing a probe by name last and only when the caller is far from where its `GitExec` is built.

The four flat public wrappers `remote_branch_head_sha`, `remote_branch_ahead_count`, `push_branch` and `branch_head_sha` keep their names and flat return shapes with no scheduled migration. A caller moves onto a three-valued answer one at a time, when it has a concrete defect.

Per-client timeouts stay as they are, each bound once in that client's `GitExec`: worktree 60 seconds local and 20 seconds remote, Local path 120 seconds, main-sync and main CI (continuous integration) reclaim 30 seconds. No unification is planned.

## Considered Options

- **A git Host port with a fake.** `host/` is a stdlib-only leaf package, and a fake git would drift from real exit codes.
- **One handle with a single comparison verb over `rev-list --left-right --count`.** It swaps the git command under many safety decisions, and its always-peeled tip read reopens the fail-open class.
- **A package of argv builders, readers and a shell.** Six files and an internal test surface for a handful of exit-code tables, and its "ports" naming invites reading it as a Host port.

## Consequences

- Two styles coexist: many argv lists for commands no probe serves stay inline.
- A missed migration surfaces as a `TypeError` at run time.
- The exit-code readings must hold on the Windows runners.
