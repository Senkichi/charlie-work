from __future__ import annotations

import copy
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any

import yaml

from charlie_work.github import ORCHESTRATOR_MANAGED_MERGE_FLAGS

# LOAD-BEARING RE-EXPORT — NOT AN UNUSED IMPORT. Do not delete; the `noqa`
# below marks a deliberate re-export, not a lint concession.
#
# Re-exported in place, not re-declared. These two dataclasses are compared and
# isinstance-checked across the seam, and two structurally identical frozen
# dataclasses are never equal to each other — so a local re-declaration breaks
# equality and isinstance at runtime without breaking any import.
#
# `tests/test_ci_fleet_seams.py` guards this seam; deletion fails the suite.
# See the matching note in github.py for the same pattern applied to
# GitHubError, where the consequence is uncaught exceptions.
from ci_fleet.config import (  # noqa: F401  (deliberate re-export)
    RunnerAllocationConfig,
    RunnerScalingConfig,
)

# ``ConfigError`` moved to ``config_validation`` (ADR-0007) so section modules can
# raise it without a lazy import of this module; ``charlie_work.config.ConfigError``
# remains the public name and is the same class object.
from .config_validation import ConfigError  # noqa: F401  (deliberate re-export)
from .config_validation import (
    AtLeastOne,
    BoolTolerant,
    Coerced,
    CoercedLenient,
    CommandTemplate,
    Entries,
    FieldError,
    Check,
    FieldRules,
    Finite,
    HostWideOnly,
    InRange,
    LenientMapping,
    NonEmpty,
    NonEmptyRaw,
    NonNeg,
    NotNull,
    NullIsDefault,
    Note,
    OneOf,
    Positive,
    Regex,
    RelativePath,
    Typed,
    Verbatim,
    field_rules,
    field_specs,
    run_section_hooks,
    unknown_sections_error,
    validate_section,
)
from .test_adequacy_globs import DEFAULT_TEST_PATH_GLOBS

# Re-exported from the domain module (issue #763) for the same reason
# ``RunnerAllocationConfig`` is re-exported from ``ci_fleet.config`` above:
# the dataclass lives in its own module so new code does not land in this
# over-cap monolith (file-size ratchet, issue #1442), and ``config.py`` wires
# it into ``OrchestratorConfig`` and delegates parsing to the module that owns
# the validation. ``tests/test_ci_fleet_seams.py`` guards the ci_fleet seam;
# the capacity-starvation seam is guarded by ``test_capacity_starvation_escalation.py``.
from .capacity_starvation_escalation import (  # noqa: F401  (deliberate re-export)
    RunnerCapacityEscalationConfig,
)

# Re-exported from the domain module (issue #1833) for the same reason
# ``RunnerCapacityEscalationConfig`` is re-exported from
# ``.capacity_starvation_escalation`` above: the dataclass lives in its own
# module so new code does not land in this over-cap monolith (file-size
# ratchet, issue #1442). ``config.py`` still owns the ``gh_circuit_breaker``
# section's YAML parsing/validation below and wires the dataclass into
# ``RuntimeConfig``.
from .github_capabilities.circuit_breaker import (  # noqa: F401  (deliberate re-export)
    GhCircuitBreakerConfig,
)

# Facade import, same pattern as ``.capacity_starvation_escalation`` above:
# the ``deescalation`` section's scoped-extraction validation lives in its
# own module so new parse rules do not land in this over-cap monolith
# (file-size ratchet, issue #1442); ``build_config_from_data`` delegates to
# it below.
from .deescalation_config import project_scoped_keys

# Issue #1976: the deprecated-key registry lives in its own leaf module so
# ``load_config`` can emit ``config_key_deprecated_read`` at the point a
# layer file was actually read (per-layer source attribution, not the merged
# view) without this over-cap monolith growing a second registry.
from .config_deprecations import emit_deprecated_key_reads, repo_state_path

# Re-exported from the domain module (issue #1978) for the same reason
# ``RunnerCapacityEscalationConfig`` is re-exported above: the dataclass
# lives in its own module so new fleet-scoped knobs do not land in this
# over-cap monolith (file-size ratchet, issue #1442); ``config.py`` wires it
# into ``OrchestratorConfig`` and the generic section loop validates it.
from .test_slots import SlotPoolConfig  # noqa: F401  (deliberate re-export)
from .dashboard.config import DashboardConfig  # noqa: F401  (deliberate re-export)
from .fleet_supervisor_config import (  # noqa: F401  (deliberate re-export)
    FleetSupervisorConfig,
)
from .foreman_config import ForemanConfig  # noqa: F401  (deliberate re-export)

from . import layout
from .cloud_config import CloudConfig
from .fleet_harness_caps import freeze_harness_caps
from .harnesses import REVIEWER_HARNESSES, WORKER_HARNESSES
from .main_sync_config import MainSyncConfig
from .opencode_config import OpenCodeConfig
from .role_chain import (
    RoleEntry,
    chain_of,
    check_reviewer_role_chain,
    check_role_chain,
    role_entries,
)
from .issue_comments import DEFAULT_INCLUDED_ASSOCIATIONS as DEFAULT_COMMENT_ASSOCIATIONS

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_FILENAME = "orchestrator.config.yaml"

# Root-relative path the Claude Code adapter writes to in each worktree.
CLAUDE_CODE_PROMPT_FILENAME = ".orchestrator-prompt.md"

# Worktree writer marker used to enforce single-writer-per-branch (issue #400).
WRITER_MARKER_FILENAME = ".charlie-writer.json"

# Structured outcome a worker writes when it pushed a branch but could not open a
# PR (per the ``$section_push_pr_outcome`` prompt contract); read back by
# ``worktree.read_worker_outcome``. Lives here rather than in ``worktree`` so that
# ``DispatchConfig`` can exclude it without importing ``worktree`` (which imports
# this module) -- the same arrangement as ``WRITER_MARKER_FILENAME`` above.
WORKER_OUTCOME_FILENAME = ".worker-outcome.json"

# Launcher-owned directories written into each worktree by the worker launch
# shim (the Devin CLI's ``.devin`` config directory and the
# ``.git_worktree_dir`` marker). These are NOT worker output — the shim
# materializes them and re-materializes them on every dispatch. Shared by
# ``worktree._worker_authored_dirty`` (excluded from the dirty check) and
# ``cross_repo_gate.extract_referenced_paths`` (excluded from path candidates)
# so the two modules share one definition of "launcher-owned, not evidence"
# (issue #1391). Like ``.venv``, these are structural single-directory
# constants, not a hand-maintained list of elements.
LAUNCHER_OWNED_DIRS: tuple[str, ...] = (".devin", ".git_worktree_dir")


def _normalize_injected_paths(paths: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Return path strings with Windows backslash separators normalized to '/'.

    Git reports worktree paths with forward slashes even on Windows hosts, while
    YAML/config overrides may contain backslashes if the operator writes them
    unquoted. Normalizing once at the config boundary makes matching in
    ``_worker_authored_dirty`` independent of how the separator was encoded.
    """
    return tuple(str(p).replace("\\", "/") for p in paths)


DETERMINISTIC_ESCALATION_FAILURE_KINDS: frozenset[str] = frozenset(
    {
        "worker_blocked",
        "worktree_unsafe_shim_dirt",
        "rework_branch_conflict",
        "cross_repo_hop",
        "provider_suspended",
    }
)
# Issue #807: failure kinds that escalate immediately (like
# DETERMINISTIC_ESCALATION_FAILURE_KINDS) but as ``reason_class="judgment"``
# rather than ``"mechanical"``, so the de-escalation sweep never auto-clears
# them. ``worktree_unsafe_local_commits`` — genuine unpushed local commits on
# the worktree branch — is a judgment call: returning the issue to dispatch
# actively fights the safety system that raised the escalation and risks a
# second writer on a branch that already has divergent local work.
DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS: frozenset[str] = frozenset(
    {"worktree_unsafe_local_commits", "worktree_unsafe_uncommitted_work"}
)
# Deliberately excluded: "worktree_probe_failed" (see worktree.WorktreeProbeFailedError).
# A failed safety probe (e.g. git status --porcelain hitting an index lock) is
# transient contention, not a confirmed-dirty worktree — it must take the
# ordinary redispatch-cap path instead of escalating on first occurrence
# (issue #288 follow-up, PR #314).
#
# "cross_repo_hop" (issue #1244): a dead worker whose issue scope targets
# another managed repo.  Redispatching repeats the same hop forever — the
# worker notices the content targets a sibling repo, hops to its worktree,
# and exits with zero artifacts in the dispatching repo.  Escalate on the
# first occurrence so a human can file/transfer a mirror into the target
# repo's tracker, exactly as was done by hand for #709.
#
# "provider_suspended" (issue #1342): a provider account suspension /
# insufficient-balance response (e.g. Moonshot "suspended due to insufficient
# balance").  The Claude Code CLI retries it as a transient rate-limit, so
# without this classification the orchestrator burns the full auto-redispatch
# cap (~35 min, 4 sessions) on a deterministic external billing failure before
# the operator hears about it.  Escalate on the first occurrence so the
# operator learns about a billing problem in minutes, and the issue's own
# dispatch history is not polluted by a provider outage.

# Issue #1393: pre-launch environment blocks — failure kinds that happen
# BEFORE a worker session PID exists (the worker process never started).
# These are deterministic, zero-cost, and guaranteed to repeat until the
# environment conflict is resolved (e.g. a stale foreign worktree is
# removed).  Counting them against the redispatch cap converts an operator
# hygiene problem into a fake "worker quality" escalation
# (redispatch_cap_exceeded / no_op_rework_cap_exceeded) whose text gives
# the operator no hint that the fix is "remove the stale worktree."
#
# Instead of incrementing redispatch_at, the dispatch layer records these
# in a separate blocked_environment_at list and escalates with reason
# "dispatch_blocked_environment" (including the blocking path) after the
# same max_auto_redispatch cap — so the operator sees "remove C:\...\wt",
# not "worker quality cap exceeded."
#
# Deliberately disjoint from DETERMINISTIC_ESCALATION_FAILURE_KINDS: those
# escalate on the *first* occurrence (the environment is unrecoverable
# without a human).  A blocked-environment refusal is recoverable by
# operator hygiene (remove the stale checkout), so it gets the same retry
# budget as an ordinary redispatch before escalating — just with the
# correct reason and the blocking path in the message.
#
# Issue #1494: the superseded worker survived its reap (or was live with
# no fingerprint to kill against) — the launch is refused.
PRIOR_WORKER_STILL_ALIVE_FAILURE_KIND = "prior_worker_still_alive"
PRE_LAUNCH_BLOCKED_ENVIRONMENT_FAILURE_KINDS: frozenset[str] = frozenset(
    {"worktree_foreign_writer", PRIOR_WORKER_STILL_ALIVE_FAILURE_KIND}
)


@dataclass(frozen=True)
class LabelConfig:
    ready: str = "automated-ready"
    queued: str = "agent:queued"
    in_progress: str = "agent:in-progress"
    pr_open: str = "agent:pr-open"
    reviewing: str = "agent:reviewing"
    needs_rework: str = "agent:needs-rework"
    done: str = "agent:done"
    human_needed: str = "agent:human-needed"
    prose_only_deps: str = "agent:prose-only-deps"
    merge_hold: str = "agent:merge-hold"
    # TIS-CW-7: the generic issue priority. ``<prefix><level>`` (default
    # ``priority:critical`` / ``high`` / ``normal`` / ``low``) orders fresh
    # dispatch and puts a critical issue's PR at the front of the Aviator queue
    # (``issue_priority``). A prefix, not a label: whoever files the issue
    # creates the label, so it is not a member of ``all`` or
    # ``workflow_labels``. An empty prefix turns both off.
    priority_prefix: str = "priority:"
    # Issue #1266: mechanical escalations (reason_class == "mechanical") land
    # here instead of ``human_needed``, so human attention is reserved for
    # judgment calls. Unlike ``prose_only_deps`` -- the only other
    # terminal-but-not-workflow_labels label (intake adds it and strips it
    # again via issue #1902's re-check) -- this one IS actively
    # added/removed by automated ``labels.py`` transitions (the
    # "operator_queued"/"redispatch_operator_queued" edges and the
    # de-escalation cap-exhaustion path), so it must be a member of
    # ``workflow_labels`` (so a transition away from it correctly strips it
    # via ``_compute_remove``) and of ``all`` (so ``bootstrap_labels``
    # creates it on GitHub).
    operator_queue: str = "agent:operator-queue"
    # Issue #1686: the operator-applied escape hatch for the collect-only
    # gate's fail-closed verdict. Applied to a PR -- never an issue -- by a
    # human operator to waive that head's failing findings (legitimate test
    # deletions/renames) after review; the gate reads the PR's LIVE labels
    # at run time, and the review packet surfaces exactly what was waived on
    # the reviewed head. Member of ``all`` so ``bootstrap_labels`` creates
    # it on the repo, and deliberately NOT of ``workflow_labels``,
    # ``terminal``, or ``active``: the label state machine only ever manages
    # issue lifecycle labels, and this one is applied/removed by humans only
    # (including persisting across ``synchronize`` -- a label applied for
    # head A legitimately remains on head B).
    collect_gate_exempt: str = "collect-gate-exempt"
    # Local-file issue source (``local_issues.py``): the worker's commits are
    # on its branch and there is no remote to publish them to, so the branch
    # itself is the deliverable and a human reviews/merges it. Terminal (holds
    # the issue out of dispatch via ``_is_dispatchable``) but NOT an
    # escalation: nothing went wrong, so it must not share ``human_needed`` /
    # ``operator_queue`` and inflate every escalation count. Set by the
    # "local_work_ready" edge, so -- like ``operator_queue`` above -- it is a
    # ``workflow_labels`` member (a re-arm strips it) and in ``all``.
    review_ready: str = "agent:review-ready"
    # Issues #1756-#1758 (cross_repo_gate positive-evidence redesign, design
    # doc "cross_repo_gate: root cause, precision audit, and redesign
    # recommendation", Option B): the operator's one-step recovery valve for
    # a residual cross-repo-gate false positive. Checked by
    # ``dispatch_state.py`` *before* either cross-repo gate runs -- when an
    # issue carries this label, both ``cross_repo_gate`` and
    # ``cross_repo_scope_gate`` are skipped entirely for that issue and
    # dispatch proceeds normally. Member of ``all`` so ``bootstrap_labels``/
    # the automatic startup ensure creates it on every managed repo, and
    # deliberately NOT of ``workflow_labels``, ``terminal``, or ``active``:
    # like ``collect_gate_exempt``, this is a human-applied escape hatch, not
    # a state the label-transition machine ever adds or removes on its own.
    cross_repo_override: str = "agent:cross-repo-override"
    # TIS-CW-6: the generic per-issue model tier. An issue labelled
    # ``<prefix><tier>`` (default ``model:opus``) launches on the first worker
    # chain entry of that model family (``model_tier``). A prefix, not a label:
    # whoever files the issue creates the label, so it is not a member of
    # ``all`` or ``workflow_labels``. An empty prefix turns the routing off.
    model_tier_prefix: str = "model:"
    # Spec C2 (host_routing): ``<prefix><host>`` names the orchestrator that owns an issue.
    host_prefix: str = "host:"
    # ADR-0010: ``<prefix><foreman>`` marks a foreman-owned (authored) issue —
    # the GitHub-side truth of which foreman claims an issue; ``state.json``
    # only caches it. A prefix, not a label: whoever authors the issue creates
    # the label, so it is not a member of ``all`` or ``workflow_labels``.
    foreman_prefix: str = "foreman:"

    @property
    def terminal(self) -> set[str]:
        return {
            self.done,
            self.human_needed,
            self.prose_only_deps,
            self.operator_queue,
            self.review_ready,
        }

    @property
    def active(self) -> set[str]:
        return {self.queued, self.in_progress, self.pr_open, self.reviewing, self.needs_rework}

    @property
    def all(self) -> list[str]:
        return [
            self.ready,
            self.queued,
            self.in_progress,
            self.pr_open,
            self.reviewing,
            self.needs_rework,
            self.done,
            self.human_needed,
            self.prose_only_deps,
            self.merge_hold,
            self.operator_queue,
            self.collect_gate_exempt,
            self.review_ready,
            self.cross_repo_override,
        ]

    @property
    def workflow_labels(self) -> set[str]:
        """All workflow labels (agent:* states) excluding the ready marker.

        ``merge_hold`` is intentionally excluded: it is a transient operator
        signal, not a workflow state. Including it here would make every
        non-terminal transition (``review_started``, ``rework_requested``, …)
        strip the hold from the issue, violating the issue #496 persistence
        requirement. Terminal transitions strip it explicitly via ``extra_remove``
        (see ``labels._edges``).
        """
        return {
            self.queued,
            self.in_progress,
            self.pr_open,
            self.reviewing,
            self.needs_rework,
            self.done,
            self.human_needed,
            self.operator_queue,
            self.review_ready,
        }


@dataclass(frozen=True)
class DispatchConfig:
    default_limit: int = 3
    branch_prefix: str = "agent/issue"
    # Issue #1598: issue labels that mark a bound PR as human-merged — the
    # fleet never queues or merges such a PR itself. When the bound issue
    # carries any label in this tuple at merge-decision time, the PR is
    # excluded from merge-train candidates, the mergequeue label / direct
    # merge is skipped, and the issue is transitioned to
    # ``agent:operator-queue`` with ``reason_class="policy"`` and a single
    # orchestrator-generated PR comment saying the PR is approved and awaits
    # a human merge. Default empty so current behaviour is unchanged until
    # the operator opts in. The check reads the live issue labels at decision
    # time (same source the merge-hold check uses), not a cached snapshot,
    # so an operator adding or removing the label mid-flight takes effect on
    # the next pass.
    human_merge_labels: Annotated[tuple[str, ...], Typed, NotNull] = ()
    # Issue #2920: required checks only the operator can clear (an approval-label
    # gate), not a code push. When EVERY failed required check on a PR is listed
    # here, that failure is the PR's sole janitor failure, and its bound issue carries
    # a ``human_merge_labels`` label, review skips the ``request_changes`` verdict, the
    # flake rerun and the rework worker, and parks the issue on
    # ``agent:operator-queue`` directly (see ``operator_gated_route``). A name here
    # only matters if it is also in ``auto_merge.required_checks``. Default empty:
    # every failed required check routes to rework exactly as before.
    operator_gated_checks: Annotated[tuple[str, ...], Typed, NotNull] = ()
    # Spec C2 (host_routing): this orchestrator's host name; None = every issue is local.
    host: Annotated[str | None, Typed, NonEmpty] = None
    default_host: Annotated[bool, Typed, NotNull] = True
    # Package template rendered for worker prompts. "worker.md" targets Devin
    # sessions (skills-based loop); "worker_claude_code.md" targets Claude Code
    # workers (direct shell loop). A repo-local prompts dir overrides by filename.
    worker_template: str = "worker.md"
    # Package template rendered for rework prompts. Mirrors worker_template so the
    # orchestrator has a single source of truth for the rework prompt filename.
    rework_template: str = "rework.md"
    # Runner prefix the worker/rework prompts tell workers to run, e.g.
    # "uv run --directory server pytest" for a repo whose pyproject.toml is not at
    # the root. The prompt appends the impacted test files and "-q --tb=short".
    # Empty (default) derives it from the repo's own pyproject.toml -- the extra or
    # dependency group that declares pytest -- and, when nothing is derivable,
    # tells the worker to use the command the repository documents in CLAUDE.md.
    # See prompt_test_command.
    test_command: Annotated[str, Typed, NullIsDefault] = ""
    # Kill switch for the selector probe. On (default), a worker or rework prompt asks
    # ``ci-fleet select`` whether it can narrow anything before it tells the worker to
    # run ``ci-fleet test`` (once per pass per repo, not once per prompt); a selector
    # that can only answer ``full`` (stale or missing selection map) leaves the
    # hand-picked targeted command in place, so the worker is not handed a serial run
    # of the whole suite. Off skips the probe: the prompt trusts the static
    # preconditions alone. See selection_wrapper.probe_selection.
    worker_selection_probe: Annotated[bool, Typed, NullIsDefault] = True
    # Global concurrency governor: cap total live worker sessions across fresh,
    # rework, and recovery dispatch. Unset/0 preserves current unlimited behavior.
    max_concurrent_sessions: int = 0
    # Issue #1129: open-PR backpressure for fresh-issue dispatch. When > 0,
    # fresh dispatch is clamped to max(0, max_open_agent_prs - open_pr_count)
    # where open_pr_count is the number of open PRs whose head ref matches
    # ``branch_prefix`` (recomputed each pass from live GitHub state). This
    # paces fresh dispatch to the review/merge lane rather than worker
    # throughput, preventing the open-PR queue from deepening without bound.
    # Rework, conflict-rework, recovery, and review dispatch are NOT gated --
    # they reduce verification debt rather than adding to it. 0 = off,
    # preserving current behavior.
    max_open_agent_prs: Annotated[int, Typed, NonNeg] = 0
    # Issue #1770: CI-capacity headroom for fresh-issue dispatch. When > 0,
    # fresh dispatch additionally clamps to ci_headroom_available()'s reading
    # for this repo -- floor(registered_runner_capacity * ratio) minus live
    # queued+in_progress CI *job* demand, both already measured by ci_fleet's
    # runner_allocation pass (see ci_headroom.py; no new
    # GitHub calls). Paces fresh PR creation to the repo's actual CI
    # throughput instead of only to worker concurrency, so the in-flight-PR
    # queue stops outrunning what CI can drain (runner-starvation.md
    # Option C).
    #
    # This is a runner-SLOT headroom, not a PR count: one PR can fan out to
    # several CI jobs (a matrix workflow), and that fan-out factor is
    # repo-specific and not represented in the ratio. A ratio of 1.0 means
    # "stop dispatching once every runner is busy", which halts fresh
    # dispatch on a repo whose runners are simply keeping up with healthy
    # load (demand == capacity, zero queue is NOT saturation) -- pick a
    # ratio meaningfully above 1.0 for a repo with multi-job PRs, and expect
    # to tune it per repo rather than reusing one value fleet-wide. See
    # ci_headroom.py's module docstring for the full rationale.
    #
    # Repos with no self-hosted runner_allocation entry (e.g. public
    # charlie-work's hosted-runner repos) have no reading to clamp against,
    # so dispatch itself is unaffected -- ci_headroom_available() returns
    # None (fail-open, never a hard 0) for them, derived from whether
    # ci_fleet's plan carries the repo at all, never a repo-name list. This
    # is NOT silent, though: an unclamped repo still gets a rate-limited
    # ci_headroom_unavailable diagnostic event in its own events.db (at most
    # once per reason per max_data_age_minutes) so the fail-open condition
    # stays visible without flooding the store.
    # Rework, conflict-rework, recovery, and review dispatch are NOT gated,
    # same rationale as max_open_agent_prs -- they reduce WIP rather than
    # adding to it. 0 = off, preserving current behavior.
    ci_capacity_headroom_ratio: Annotated[float, Typed, NonNeg] = 0.0
    # Issue #1843: host-load backpressure for every dispatch lane that can
    # launch a worker (fresh, rework, and the loop's shared wave budget).
    # Unlike max_open_agent_prs/ci_capacity_headroom_ratio this term is NOT
    # fresh-dispatch-only: a rework launch spawns a real local suite too,
    # and the host does not care which lane oversubscribed it.
    #
    # The probe (host_load.py) reports two readings per pass, both scoped to
    # orchestrator-attributable trees (issue #1943 -- see host_load.py);
    # the governor applies two terms (issue #1903 recalibration):
    #
    # * ``host_load_max_pytest_trees`` -- the primary governor. Counts
    #   distinct live pytest *suites* (a suite's xdist workers fold into
    #   its tree, so the count does not scale with ``-n``) and clamps the
    #   pass's dispatch limit to the remaining suite headroom
    #   ``max(0, cap - live_trees)`` -- a partial grant near the cap
    #   instead of a hard 0. One dispatch ≈ one new suite, so headroom is
    #   measured in the same units as the limit it binds.
    # * ``host_load_max_pytest_processes`` -- the fan-out brake. Counts
    #   total processes inside those trees and clamps the limit to 0 when
    #   the count strictly exceeds this threshold. This is the term that
    #   still catches what a tree cap cannot: ONE suite run at a
    #   pathological ``-n`` width. Raw process count scales with ``-n``,
    #   not with real load (the #1903 miscalibration: at ``cpu_count`` the
    #   brake tripped at ~2 ordinary suites on a 16-core host and
    #   hard-stopped dispatch while CPU sat at 11-27%), so it is a brake,
    #   not the governor, and its default is correspondingly higher.
    #
    # Defaults: trees = cpu_count() // 2, processes = cpu_count() * 3.
    # At the fleet's observed suite width (~6-9 processes per suite on the
    # 16-core host) both lines sit at roughly the same saturation point
    # (~7-8 concurrent suites ≈ 3x oversubscription), so the tree term
    # governs ordinary load and the process term only fires on abnormal
    # width. 0 disables a term individually; 0 on both disables the probe
    # entirely (also the effective behavior where os.cpu_count() returns
    # None). A failed measurement fails OPEN (dispatch proceeds) and is
    # reported via a rate-limited host_load_unavailable event.
    host_load_max_pytest_processes: Annotated[int, Typed, NonNeg] = field(
        default_factory=lambda: (os.cpu_count() or 0) * 3
    )
    host_load_max_pytest_trees: Annotated[int, Typed, NonNeg] = field(
        default_factory=lambda: (os.cpu_count() or 0) // 2
    )
    # Repo-root-relative paths copied into each worktree after creation
    # (e.g. [".devin"]). Copy-not-link (workers may write marker files);
    # skip-if-tracked (tracked paths are already present). Errors surface as
    # values in SessionRecord.error.
    materialize_dirs: Annotated[tuple[str, ...], Coerced] = ()
    # Base ref for fresh worktree creation. Empty string (default) means auto-resolve
    # to origin/<default-branch>. If set, must be a valid git ref (e.g., "origin/main",
    # "HEAD", or a commit SHA). When the resolved base ref is a remote-tracking ref
    # (origin/<branch>), git fetch is run before worktree creation to ensure the
    # worktree bases off the latest remote tip instead of a stale local HEAD.
    base_ref: Annotated[str, Typed] = ""
    # Dispatch order: "oldest" (default) selects issues by creation date ascending,
    # "newest" selects by creation date descending (previous behavior).
    order: Annotated[str, Typed, OneOf("oldest", "newest")] = "oldest"
    # Seconds to sleep between consecutive worker-session launches within a
    # single dispatch pass (fresh or rework lane). Bursting several launches
    # back-to-back can trip a provider's message rate limit (observed:
    # Devin's "overall message rate limit" firing when 3 sessions launched
    # within 6 seconds, killing all three instantly). 0 disables the stagger.
    launch_stagger_seconds: Annotated[int, Typed, BoolTolerant, NonNeg] = 45
    # Per-pass cap for merge-finalization of merged-PR-referenced ready issues
    # (label transition + close). A large backlog of closed issues carrying a
    # stale ready marker cannot monopolize a pass. 0 disables finalization.
    finalize_limit: Annotated[int, Typed, BoolTolerant, NonNeg] = 25
    # Worktree-relative paths owned by the orchestrator and excluded from
    # "is the worktree dirty?" checks. By default the Claude Code adapter's
    # in-worktree prompt file and the per-worktree writer marker are excluded.
    # The Devin shell adapter writes rendered prompts outside the worktree, and no
    # orchestrator code copies them into ``.devin/prompts/...`` by default;
    # operators whose config materializes such a directory or whose worker
    # writes prompt files back into the worktree must set ``injected_paths``
    # explicitly. Paths are normalized to forward slashes so Windows-style
    # backslash separators in config still match git-reported paths.
    injected_paths: Annotated[tuple[str, ...], Typed] = ()
    # Issue comments rendered into the worker prompt (issue #872). A worker that
    # only sees ``issue.body`` cannot see the comment that corrected it.
    #
    # The include filter is an allow-list on GitHub's ``authorAssociation``, not
    # a deny-list of bot logins: a new bot then needs no code change to be
    # excluded, and the comment payload carries no ``is_bot`` field to key off.
    # ``viewerDidAuthor`` looks like the natural self-filter and is the wrong
    # one -- the orchestrator authenticates as the operator's own account, so it
    # is true for exactly the human corrections this feature exists to deliver.
    worker_prompt_comment_associations: Annotated[tuple[str, ...], Typed, NotNull] = (
        DEFAULT_COMMENT_ASSOCIATIONS
    )
    # Logins whose comments are dropped regardless of association. Empty by
    # default; the escape hatch for a bot that comments as a COLLABORATOR, or
    # for the orchestrator's own future issue-side chatter.
    worker_prompt_excluded_comment_authors: Annotated[tuple[str, ...], Typed, NotNull] = ()
    # Prompt budget. Newest comments win when either bound binds, and the
    # rendered block says how many were dropped rather than truncating silently.
    # 0 disables the respective bound.
    worker_prompt_max_comments: Annotated[int, Typed, NonNeg] = 20
    worker_prompt_max_comment_chars: Annotated[int, Typed, NonNeg] = 12000
    # Issue #946: maximum age (in minutes) of the most recent non-empty
    # ``dispatch`` event (payload ``issue_numbers != []``) before a warning
    # fires while the unfiltered backlog is observed to be non-empty. 0
    # disables the check.
    dispatch_staleness_minutes: Annotated[int, Typed, NonNeg] = 240
    # Issue #1682: maximum idle time (in minutes) of a dependency root blocker
    # before an otherwise-silent ``all_ready_blocked_by_dependencies`` backlog
    # fires ``dependency_root_blocker_idle`` instead. "Idle" means no recorded
    # progress on the root -- the newest of its GitHub ``updatedAt`` and any
    # past-dated ``*_at``/``*_since`` timestamp on its ``state["issues"]`` /
    # linked ``state["prs"]`` entries is older than this window (a root with
    # no recorded progress at all counts as idle). 0 disables the bound,
    # restoring the unconditional #1110 exemption. Defaults to 24h: short
    # enough that a wedged root is surfaced within a day, long enough that a
    # root merely waiting out a slow CI cycle or an overnight review is not
    # paged as stuck.
    dependency_stall_minutes: Annotated[int, Typed, NonNeg] = 1440
    # Issue #1944: on a repo with no remote, an agent branch whose commits are
    # unreachable from the default branch can never become "pushed" — there is
    # nowhere to push — so refusing to reset it escalates the issue on every
    # requeue until someone deletes the branch by hand. When ON (default), the
    # refuse-to-reset path in ``create_worktree`` archives the tip to a local
    # ``archive/<branch>-<utc-date>`` branch and resets/recreates from the
    # default branch instead of escalating; a ``worktree_local_commits_archived``
    # event records the archive ref. Set to false to restore the
    # refuse-and-escalate behavior. Repos WITH an origin remote are unaffected —
    # unpushed commits there keep refusing either way, because a salvage push
    # is real.
    archive_unreachable_local_commits: Annotated[bool, Typed] = True
    # Issue #2289: a fresh redispatch whose previous attempt died of a provider
    # throttle (rate_limited, quota_exhausted, ...) is seeded from the work that
    # death preserved (rescue ref or attempt ref) instead of restarting from the
    # base, so an issue needing more than one rate-limit window can finish. ON by
    # default; set to false to restore the always-clean-base behavior. Any
    # conflict or error falls back to the clean base either way.
    resume_throttled_attempts: Annotated[bool, Typed] = True
    # Issue #2847: a dead worker's committed work can be stranded by ONE
    # transient failure of the sweep's salvage push (e.g. ``push_failed:
    # command timed out after 60s`` through a pre-push gate on a loaded host).
    # Left alone, the next redispatch reads that commit as divergent local work
    # and escalates ``worktree_unsafe_local_commits`` to a human. This many
    # attempts per issue re-push it first (``salvage_retry``); an attempt is
    # spent when it starts and is visible at
    # ``state["issues"][n]["salvage_push_retries"]``. A rejected push, or a
    # remote that moved, still escalates at once -- the retry only ever
    # fast-forwards. 0 restores the escalate-on-first-sight behavior.
    salvage_push_retries: Annotated[int, Typed, NonNeg] = 3

    def __post_init__(self) -> None:
        # Normalize to a tuple of forward-slash strings. The writer marker is
        # always excluded so it can never be mistaken for worker-authored work.
        if self.injected_paths:
            base = list(self.injected_paths)
        else:
            base = [CLAUDE_CODE_PROMPT_FILENAME]
        for protocol_file in (WRITER_MARKER_FILENAME, WORKER_OUTCOME_FILENAME):
            if protocol_file not in base:
                base.append(protocol_file)
        object.__setattr__(self, "injected_paths", _normalize_injected_paths(base))
        # Coerce the comment-filter sequences here rather than only in
        # ``load_config``: this is the one path every construction goes through,
        # so a direct ``DispatchConfig(...)`` in a test or a caller cannot smuggle
        # in a list and silently make a frozen instance unhashable. A bare string
        # is wrapped rather than iterated -- ``tuple("OWNER")`` would otherwise
        # yield five single-character "associations" that match nothing.
        for field_name in (
            "worker_prompt_comment_associations",
            "worker_prompt_excluded_comment_authors",
            "human_merge_labels",
            "operator_gated_checks",
        ):
            value = getattr(self, field_name)
            normalized = (str(value),) if isinstance(value, str) else tuple(str(v) for v in value)
            object.__setattr__(self, field_name, normalized)


@dataclass(frozen=True)
class ReviewConfig:
    # Enforced in record_review: past this many request_changes cycles the PR
    # escalates to a human instead of another rework dispatch. 2 per operator
    # decision (2026-07-01) — iteration past ~2 rounds thrashes.
    max_rework_cycles: int = 2
    require_tests_or_rationale: bool = True
    require_issue_link: bool = True
    # Enforced in review()'s janitor gate: past this many rework routes for a
    # genuine merge conflict (mergeable=CONFLICTING or mergeStateStatus=DIRTY),
    # the PR escalates to a human instead of looping forever. Without this cap
    # a conflicting PR that a rework worker never actually rebases re-logs the
    # identical janitor_gate failure every pass indefinitely (cost-spirals.md
    # Finding 1).
    max_conflict_rework_attempts: int = 2
    # Same as max_conflict_rework_attempts, for the janitor's no-op-rework
    # signal (a rework cycle that pushed no actual content change — same
    # patch-id/head as the last request_changes verdict). Previously detected
    # but never consumed by anything (pr-lifecycle.md "janitor_blocked zero
    # readers" finding).
    max_no_op_rework_attempts: int = 2
    # Issue #765: orthogonal stall bound for _route_janitor_gate_failure_to_
    # rework's passive wait. max_conflict_rework_attempts/max_no_op_rework_
    # attempts only advance on a SETTLED head change (merge_conflict) or a
    # fresh non-pending detection (no_op_rework) -- both require the issue to
    # leave `rework_requested` at least once. A PR whose head simply stops
    # moving while queued (nobody dispatched a worker, or the worker's rework
    # brief was empty -- see issue #765's "relationship to the empty-findings
    # defect") never produces that signal, so it can sit in the passive
    # janitor_blocked wait forever: PR #696 spun 55 `rework_already_pushed`
    # events over 24h+ with its attempt count already AT the cap and the
    # rescue tier never even attempted, because the cap/rescue check below is
    # only reachable via progress. This bound fires independently of attempts
    # count: once the head has been observed unchanged for this long while
    # the issue is `rework_requested` (queued, nobody actively working),
    # escalate regardless of how many attempts have been burned. Only a HEAD
    # CHANGE resets the clock -- a live `dispatched` session pushing a real
    # commit resets it, but idle dispatched time (and a same-head status
    # flip, e.g. reconcile's issue_active_label_with_open_pr self-heal
    # normalizing the label away from rework_requested and back) still
    # counts toward the bound; see the call site. 240 minutes (4h)
    # matches WatchdogConfig.redispatch_window_minutes, this codebase's
    # existing convention for "how long a stuck fleet item may sit before
    # it's treated as abnormal" -- long enough to absorb normal dispatch
    # queueing latency under fleet load, short enough to bound the failure
    # mode to hours instead of the unbounded, indefinite spin this issue was
    # filed over.
    rework_stall_minutes: int = 240
    # Issue #1268 (W11), item 3: record_review's PR-comment gate used to
    # fire only for request_changes and only when a caller passed
    # comment=True (the CLI's `charlie verdict --comment`). Every other
    # terminal decision (approved, blocked) and every automated caller
    # (dispatch_reviews' reap path, rescue's approved exit, etc.) recorded a
    # verdict with no corresponding PR-visible trace -- a human or peer
    # agent reading the PR thread saw nothing. True posts a
    # "## Fleet review - round K - <decision>" comment for every terminal
    # decision (still excluding an in-call escalation, which the rescue
    # tier and the rework-cap path already comment on themselves -- see
    # record_review's gate). False restores the old silent default; the
    # CLI's `--comment` flag remains a force-on override on top of this,
    # not replaced by it.
    post_verdict_comment: bool = True
    # Issue #1274 (W17): follow-up policy for `_detect_ci_run_never_created`'s
    # existing "zero check suites" signal (workflow.py) -- close/reopen (or an
    # empty-commit fallback) the PR to try to force GitHub Actions to create
    # the missing check-suite run. This field governs ONLY the wait between
    # successive retrigger attempts on the SAME still-missing head; it is
    # never consulted by the detector itself, which has its own independent
    # grace window (auto_merge.ci_run_never_created_grace_minutes) before it
    # will even report a head as never-created. Two grace periods gating the
    # same underlying condition would be the invalid-state smell this
    # codebase's design explicitly avoids -- keep them separate by contract,
    # not just by accident. 15 minutes gives a retriggered run enough time to
    # actually appear before another attempt is considered.
    stale_checks_grace_minutes: Annotated[int, Typed, NonNeg] = 15
    # Same issue: bounds how many retrigger attempts (close/reopen or
    # empty-commit, combined -- one shared counter, not two) a single PR gets
    # before this codebase escalates it to a human via `_escalate_issue`
    # instead of retrying forever. Mirrors max_conflict_rework_attempts /
    # max_no_op_rework_attempts's role for their respective failure modes: a
    # small bound that absorbs transient GitHub-side propagation lag without
    # spinning indefinitely on a PR where retriggering mechanically cannot
    # help (e.g. a workflow file itself is broken).
    stale_checks_max_retriggers: Annotated[int, Typed, NonNeg] = 3
    # Issue #1132: a transient GraphQL repo-resolution failure (e.g. during a
    # ~7-minute network/ISP dip) was classified as a permanent
    # ``foreign_issue_ref`` park because ``GitHubNotFoundError`` conflates
    # repository-level resolution failures with issue-level 404s. Two knobs
    # bound the damage so a wrong park costs hours, not forever:
    #
    # ``foreign_issue_ref_confirm_passes``: require this many consecutive
    # not-found passes before parking durably. A transient window (minutes)
    # clears before 2 typical 5-minute passes complete. 1 preserves the
    # original one-pass park behavior (use only if the classification guard
    # alone is trusted). Legacy markers without a ``confirmations`` field are
    # treated as already-confirmed so existing parks are not re-processed.
    foreign_issue_ref_confirm_passes: Annotated[int, Typed, AtLeastOne] = 2
    # ``foreign_issue_ref_reprobe_hours``: re-probe a parked marker via REST
    # ``issue_view`` on this cadence; if the issue now resolves, clear the
    # marker, emit an event, and resume per-PR processing. A wrong park
    # self-heals in hours instead of sitting forever. 0 disables self-heal
    # (operator-only remedy via ``charlie unescalate --pr``).
    foreign_issue_ref_reprobe_hours: Annotated[int, Typed, NonNeg] = 24
    # Issue #1642: case-insensitive substring markers that flag a
    # ``request_changes`` finding as asking for a human/operator decision.
    # ``record_review`` runs ``review_decision.human_decision_marker_match``
    # over the verdict's ``required_changes`` (post-#792 derivation, so a
    # human call written into ``summary`` instead of the structured list is
    # caught identically) and reclassifies a match to ``blocked`` -- the
    # escalation sink ``prompts/review.md`` already defines for "human input
    # is needed". The default set is derived from that prompt's own wording
    # plus the PR #1641 incident text. Keeping the list here, not in code,
    # lets the operator tune precision/recall without touching the matching
    # logic; a false positive costs an operator glance plus ``charlie
    # unescalate``, while a false negative repeats the incident (automated
    # rework asserting an operator decision that never happened).
    #
    # Markers are DECISION PHRASES, never the bare nouns "human"/"operator"/
    # "sign-off": those are ordinary domain vocabulary in the repos this
    # fleet works on ("operator HTTP Basic", ``operator_stop_drained``, "an
    # operator-kind marker", "not legal sign-off"). With bare nouns, 12 of
    # the first 16 reclassifications fleet-wide were false positives, and
    # nobody gave them the "operator glance" -- they parked agent-doable PRs
    # under agent:human-needed for days. The phrase set below keeps all 4
    # genuine human calls in that corpus (pinned verbatim in
    # tests/test_human_decision_marker_corpus.py).
    human_decision_markers: Annotated[tuple[str, ...], Typed, NotNull] = (
        "human call",
        "operator call",
        "human/operator",
        "human decision",
        "operator decision",
        "human check",
        "human should",
        "human must",
        "flag for human",
        "needs a human",
        "requires a human",
        "human sign-off",
        "operator sign-off",
        "not worker-resolvable",
        "not automated rework",
        "confirm explicitly",
    )
    # Issue #2763: the review/merge lane only drives a PR the fleet OWNS (see
    # ``issue_linking.fleet_owns_pr``): one on the ``dispatch.branch_prefix``
    # namespace, whose linked issue carries ``labels.ready``, or whose issue
    # has dispatch provenance in ``state.issues``. A same-repo PR that merely
    # names an issue with a closing keyword binds to that issue (intended --
    # ``linked_issue_number``), but is NOT enough to adopt it: an operator's
    # own session PR for an issue the fleet never dispatched was reviewed and
    # handed to the merge queue over an outstanding human request-changes.
    # An un-owned PR is routed to the existing ``pr_unlinked_skipped`` path
    # (``reason: not_fleet_owned``) and is never reviewed or enqueued. Ships ON;
    # False is the kill switch and restores the old "any bound PR" behavior.
    require_fleet_ownership: bool = True

    def __post_init__(self) -> None:
        # Mirror DispatchConfig.__post_init__: ``load_config`` validates and
        # converts the YAML list to a tuple before ``validate_section``, but a
        # direct ``ReviewConfig(...)`` in a test or a caller bypasses that --
        # normalize here so a bare string is wrapped rather than iterated
        # character-by-character and a list cannot smuggle mutability into a
        # frozen instance.
        value = self.human_decision_markers
        normalized = (str(value),) if isinstance(value, str) else tuple(str(v) for v in value)
        object.__setattr__(self, "human_decision_markers", normalized)


@dataclass(frozen=True)
class QuotaProbeConfig:
    # Issue TBD: a blanket provider-throttle cooldown (claude_code.py's
    # _DEFAULT_QUOTA_COOLDOWN_HOURS, 24h) can badly outlive the real-world
    # constraint that caused it -- an operator can switch the ambient Claude
    # Code CLI to a different subscription account well before the cooldown
    # expires. When enabled, the supervisor periodically fires a single,
    # cheap, read-only Haiku-model CLI call (claude_code.run_quota_probe) and
    # clears the throttle early on a green result, instead of always riding
    # out the full cooldown window. False disables probing entirely -- the
    # cooldown then behaves exactly as before this feature existed.
    enabled: Annotated[bool, Typed] = True
    # Flat retry interval, NOT exponential backoff (deliberately distinct
    # from review_dispatch's quota_probe_interval_minutes below, which
    # doubles on each consecutive failure). The probe is cheap enough that a
    # fixed 15-minute cadence for the lifetime of the throttle is acceptable,
    # and a flat interval is simpler to reason about for "did my account
    # switch get picked up yet".
    interval_minutes: Annotated[int, Typed, AtLeastOne] = 15
    # Short alias form (matches ClaudeCodeConfig.model's convention), pinned
    # explicitly via --model so the probe never inherits ambient /model
    # state -- see ClaudeCodeConfig.model's comment for the outage this
    # guards against. A dedicated Haiku pin (distinct from claude_code.model)
    # keeps the probe cheap regardless of what model workers/reviewers use.
    model: Annotated[str, Typed, NonEmpty] = "claude-haiku-4-5"
    # Bounded synchronous subprocess timeout. A single "reply OK" prompt
    # should return in well under a minute; this is a ceiling against a hung
    # CLI process, not an expected duration.
    timeout_seconds: Annotated[int, Typed, AtLeastOne] = 60
    # Deliberately trivial: the probe only needs to prove the CLI can
    # complete a session without hitting a throttle/auth signature, not
    # produce any real work.
    prompt: Annotated[str, Typed, NonEmpty] = "Reply with the single word OK and nothing else."


@dataclass(frozen=True)
class ReconcilePassConfig:
    """Periodic in-loop reconcile: merge-lane-recovery plan §6-B.

    Wires ``OrchestratorApp.reconcile(fix=True)`` -- previously reachable
    only via the operator-invoked ``charlie mop-up --fix`` CLI command --
    into the fleet loop on a fixed cadence, so a state/label divergence
    (e.g. an escalation whose ``human_needed`` label write silently failed,
    per the plan's PRIMARY defect) is repaired automatically instead of only
    when an operator remembers to run mop-up. Most drift kinds are state-wins
    for labels: reconcile converges GitHub labels to match ``state.json``.
    It does rewrite ``status`` in a few narrow, machine-safe cases -- to the
    externally derived ``closed`` value, to clear a missing/invalid status
    key, to the terminal ``merged`` value on a finalized PR, and to the
    passive ``open_passive`` placeholder (most notably
    ``issue_active_label_with_open_pr``). It never rewrites ``status`` to an
    active dispatch/rework value and never rewrites an open escalated
    issue's ``status`` (D-2) -- a closed-while-escalated issue is
    finalized to ``closed`` like any other closed issue, but no escalated
    issue is ever re-entered into the machine -- so this is safe to run
    unattended on every repo, every cycle.
    """

    # Default True: the fleet has never run its own repair (baseline: zero
    # reconcile events ever recorded across the whole event history), and
    # the repair direction is provably safe (see class docstring). A knob
    # defaulted off would leave that divergence class unrepaired until an
    # operator remembered to flip it -- exactly the failure mode this
    # workstream exists to close. The knob exists for rollback, not opt-in.
    enabled: Annotated[bool, Typed] = True
    # detect_drift() issues two full-repo GitHub list queries (all PRs, all
    # issues) plus a GraphQL rate-limit check every time it runs -- heavier
    # than quota_probe's single cheap Haiku subprocess call, so a longer flat
    # cadence than quota_probe's 15 minutes is appropriate here. 30 minutes
    # still comfortably beats "only ever runs when an operator remembers to
    # run mop-up".
    interval_minutes: Annotated[int, Typed, AtLeastOne] = 30
    # Issue #947: ``agent:human-needed`` is a forced terminal state with no
    # other alerting -- an issue parked there (e.g. #894) is silently
    # invisible until an operator happens to look. detect_drift() reports any
    # OPEN issue that has carried the label at least this many days as
    # ``terminal_state_stale`` on every pass it stays that way (repeated
    # firing while true, matching the existing ``aviator_stale_blocked`` /
    # ``mergequeue_revoked`` alert-only kinds -- no dedup marker). 2 days
    # balances catching a genuinely stuck issue against not paging on every
    # escalation that clears same-day via ``charlie unescalate``.
    terminal_state_alert_days: Annotated[int, Typed, AtLeastOne] = 2


@dataclass(frozen=True)
class DeescalationConfig:
    """Periodic sweep that re-evaluates ``mechanical`` escalations (issue #783).

    Escalating to ``agent:human-needed`` on a process failure (dead worker,
    redispatch/rework-cycle cap, stalled worker) when the PR artifact itself
    is fine is a category error -- it was a one-way door with no automated
    re-entry. This sweep re-checks ONLY escalations recorded with
    ``reason_class == "mechanical"`` (see ``state.escalation_reason_class``);
    ``"judgment"`` escalations and any escalation with no recorded reason
    class are never auto-cleared (fail closed).

    ``max_auto_deescalations`` bounds the auto de-escalate/redispatch/
    re-escalate cycle per issue (the ``auto_deescalation_count`` field on the
    issue's state entry, never reset by this sweep -- only a human running
    ``charlie unescalate`` resets it). This is deliberately independent from
    every per-mechanism attempt cap (``max_rework_cycles``,
    ``max_auto_redispatch``, ...): this sweep never resets those counters, so
    a condition that keeps re-failing keeps re-tripping its own cap
    immediately; this counter instead bounds how many times the SWEEP itself
    may clear the human_needed door for the same issue before also leaving it
    terminal, so the outer escalate/de-escalate cycle cannot spin forever
    even if the underlying condition oscillates.
    """

    enabled: bool = True
    # Cheaper per-item than reconcile (one gh pr_view + pr_checks + pr_diff
    # per escalated-mechanical issue, no full-repo list queries), but there is
    # no urgency to re-evaluate faster than an operator would notice a fixed
    # escalation sitting idle -- 30 minutes matches reconcile_pass's cadence.
    interval_minutes: int = 30
    # Bounds the auto de-escalate -> redispatch -> re-escalate cycle per
    # issue. Once reached, the sweep stops clearing this issue's escalation
    # even if reason_class is still "mechanical" and the PR looks healthy;
    # a distinct one-time event (deescalation_cap_exhausted) makes the
    # terminal state diagnosable rather than a silently renamed one-way door.
    max_auto_deescalations: int = 2
    # Issue #1477 (Option A): ``auto_deescalation_count`` is reset only by a
    # manual ``charlie unescalate``, which also stamps
    # ``unescalate_cleared_reason``/``unescalate_cleared_at`` on the issue
    # entry. When the IDENTICAL escalation reason re-fires within this many
    # minutes of that reset, the sweep promotes the recurrence to
    # ``reason_class="judgment"`` (never auto-cleared) instead of letting the
    # reset budget re-arm a failure the human did not actually fix. 0
    # disables the promotion entirely (kill switch). 24h covers at least one
    # full dispatch -> worker -> janitor -> re-escalate cycle even on a
    # degraded-cadence fleet (the observed #1306 loop re-escalated ~36 min
    # after the 2026-08-27T00:23:54Z manual unescalate; the two 08-25
    # escalations were ~10.5h apart).
    identical_reason_recurrence_window_minutes: Annotated[int, Typed, NonNeg, NullIsDefault] = 1440
    # Issue #1314 item 2 (retained by #1768's rewrite): dedicated cadence
    # knob for the operator-queue-impact check. The check currently rides
    # the loop pass cadence (every pass); this knob lets operators slow it
    # to a dedicated interval if per-pass overhead is too high for their
    # fleet. 0 means "check every pass" (preserves the pre-knob behavior);
    # > 0 means "check every N minutes", gated by a
    # ``next_operator_queue_review_at`` timestamp in ``state.json``'s
    # ``deescalation_pass`` section.
    operator_queue_review_interval_minutes: Annotated[int, Typed, NonNeg, NullIsDefault] = 0
    # Issue #1768 (retired the #1314 item 3 raw-count gauge this field used
    # to threshold): alert threshold for the operator-queue-impact signal,
    # reused as-is rather than introduced as a new key since no fleet repo
    # currently overrides it. Units changed from "number of operator-queue
    # ROOT issues" to "number of transitively-blocked automated-ready open
    # issues" (``OperatorQueueImpact.blocked_ready_count``) -- a single root
    # issue can transitively block most of a small repo's backlog, which a
    # root-count threshold could never alarm on (the "fresh-eyes" case: 1
    # root, 17 of 21 open issues). The event now fires edge-triggered (a
    # root-set change, a threshold crossing, or an age-bucket crossing),
    # never unconditionally every pass the condition holds. 0 disables the
    # alert entirely (no event emitted regardless of impact).
    operator_queue_depth_threshold: Annotated[
        int,
        Typed,
        NonNeg,
        NullIsDefault,
        Note("blocked-ready-issue count, not root-issue count -- see issue #1768"),
    ] = 5
    # Issue #3838: minimum parked age for a sink root that transitively blocks
    # automated-ready work before the operator digest fires. The alert is on by
    # default at 24h; 0 disables the feature entirely.
    parked_root_stall_threshold_hours: Annotated[float, Typed, NonNeg, NullIsDefault] = 24.0
    # Low-rate unchanged-root-set reminder cadence for the same alert. 0
    # disables reminders while preserving first-observation and root-set-change
    # edges.
    parked_root_stall_reminder_hours: Annotated[float, Typed, NonNeg, NullIsDefault] = 24.0


@dataclass(frozen=True)
class ReviewDispatchConfig:
    # Issue #370: concurrent reviewer launcher for queued PRs. This is a
    # deterministic loop stage, not a provider governor; reviewers use
    # launch_claude_worker with no concurrency clamp for rate-limit reasons.
    enabled: Annotated[bool, Typed] = False
    # Per-PR review sidecar + log directory. MUST be distinct from
    # devin.sessions_dir so worker concurrency accounting is not poisoned by
    # reviewer processes. Empty string means "derive from runtime.state_dir"
    # (layout.reviews_dir_default) rather than a fixed literal -- see
    # paths.resolved_layout, the single place that resolves this sentinel.
    reviews_dir: Annotated[str, Typed] = ""
    # Local-only process bound. 0 means unlimited; raise this only if local
    # CPU/disk from concurrent reviewer worktrees becomes a visible bottleneck.
    # Default is 2 so a host that enables review_dispatch without overriding
    # this key does not run an unbounded number of local Claude Code reviewers.
    max_local_review_processes: Annotated[int, Typed, BoolTolerant, NonNeg] = 2
    # Provider-token budget slots. Limits how many reviewers can be in flight
    # simultaneously against the Claude usage budget. When a slot frees (a
    # reviewer finishes), the next poll dispatches another. 0 means unlimited.
    max_concurrent_reviews: int = 3
    # Base interval between quota-probe attempts after a reviewer launch hits
    # the usage wall. A probe is a single reviewer launch; this many minutes
    # must elapse before the next probe. Each consecutive probe that hits the
    # wall again doubles the interval (see quota_probe_max_interval_minutes)
    # instead of relaunching a real reviewer session into the wall every
    # ``quota_probe_interval_minutes`` for the duration of a live provider
    # outage (cost-spirals.md Finding 2: "No escalation backoff").
    quota_probe_interval_minutes: int = 15
    # Cap on the exponential probe backoff described above, in minutes. 240
    # (4h) keeps the floor below quota_reset_hours's default 5h window so a
    # probe is still attempted at least once before/around the window's
    # natural expiry. 0 disables the cap (backoff grows unbounded).
    quota_probe_max_interval_minutes: Annotated[int, Typed, NonNeg] = 240
    # Approximate provider usage-limit reset window in hours. When a reviewer
    # launch hits the wall, the global reviewer quota is held exhausted for at
    # least this long while probes run every ``quota_probe_interval_minutes``.
    quota_reset_hours: int = 5
    # Maximum reviewer dispatch attempts per PR before escalating to a human.
    # A dispatch attempt is counted each time a reviewer is launched; the
    # counter resets when a verdict is recorded or a new packet is generated
    # for an advanced head. Without this cap, a PR that never produces a
    # verdict (e.g. every reviewer hits the session limit) is re-dispatched
    # indefinitely, burning quota every stale-claim interval.
    max_review_dispatch_attempts: Annotated[int, Typed, AtLeastOne] = 3
    # Maximum consecutive UNDETERMINED (unreadable/empty reviewer log)
    # classifications for the same PR before the rollback stops preserving
    # the attempt budget (issue #1069). The first N consecutive undetermined
    # deaths are treated as transient I/O hiccups — the claim is rolled back
    # and the attempt counter decremented, exactly like the throttle path but
    # without arming fleet-wide backoff. Once the streak exceeds this value
    # the condition is persistent, not transient: subsequent undetermined
    # deaths become counted failures (attempt counter NOT decremented) so the
    # existing ``max_review_dispatch_attempts`` cap can converge and escalate
    # rather than redispatching forever with no cap and no backoff — the same
    # outage shape as #1342-1346 via a new path. The streak resets on any
    # definitive outcome (throttled, not-throttled, verdict recorded, new
    # packet, operator unescalate). 0 disables the bound (preserves the
    # pre-fix unbounded rollback — not recommended).
    max_consecutive_review_log_unreadable: Annotated[int, Typed, NonNeg] = 3
    # Issue #1808: a dead reviewer whose terminal result event is an
    # ``api_error`` with a provider-side status (429/500/502/503/529) is a
    # provider outage, not a PR defect. The first N consecutive such deaths on
    # one PR roll back the claim without consuming the dispatch attempt budget
    # and arm the fleet-wide reviewer backoff; past N they become counted
    # failures so a persistent per-PR poison still converges on the
    # ``max_review_dispatch_attempts`` cap. The streak resets on any definitive
    # outcome (recorded verdict, non-api death, new packet, operator
    # unescalate). 0 disables the rollback (api errors count as before).
    max_consecutive_review_api_errors: Annotated[int, Typed, NonNeg] = 3
    # Maximum agentic turns for a reviewer session. Caps token spend per
    # review by limiting how many tool-call round-trips the reviewer can make.
    # 0 means unlimited (preserves pre-existing behavior). 40 is generous for
    # a review (read diff, read tests, read a few source files, write verdict)
    # but prevents unbounded codebase exploration.
    review_max_turns: Annotated[int, Typed, NonNeg] = 40
    # Issue #2837: incremental re-reviews. When a reviewed PR's head moves
    # with a rework push, the next review is an incremental round: the packet
    # carries a PR-relative interdiff built from the last round's archived
    # diff.patch (files whose per-file patch changed since that round -- no
    # base-merge noise, unlike the three-dot ``gh.compare_diff`` interdiff) and
    # the reviewer is asked to re-check every prior finding, review the
    # interdiff files in full, and open the full diff only for dependent
    # context. False is the kill switch for the whole feature (the archived
    # interdiff, the incremental prompt procedure, and the smaller turn
    # budget below): today's full-diff prompt, three-dot interdiff, and flat
    # ``review_max_turns`` budget come back.
    incremental_review: Annotated[bool, Typed] = True
    # Issue #2837: agentic turn cap for an incremental review round, used
    # whenever the incremental procedure is rendered (a moved-head rework with
    # an archived last-round diff). The #1439 structure/miss-streak escalation
    # still applies on top of this base. 0 falls back to the flat
    # ``review_max_turns`` budget (today's behaviour); setting it equal to
    # ``review_max_turns`` does the same. Legacy ``fallback`` rounds and
    # first reviews always use ``review_max_turns``.
    incremental_review_max_turns: Annotated[int, Typed, NonNeg] = 20
    # Diff line count above which the review prompt includes a diff-size
    # warning and a per-file summary instead of encouraging the reviewer to
    # read the entire diff in one shot. 0 disables the threshold (always
    # include the full diff guidance). 500 lines is ~12K tokens, a reasonable
    # single-read budget; beyond that the reviewer should read file-by-file.
    diff_line_threshold: Annotated[int, Typed, NonNeg] = 500
    # Issue #1439: structure-aware reviewer turn cap. The flat
    # ``review_max_turns`` budget ignores the size of the files a diff touches,
    # so a PR threading a monolith (e.g. workflow.py at ~25k lines) burns the
    # whole turn budget on grep -> Read-window navigation without ever reaching
    # a verdict, then retries the identical flat budget on the next dispatch.
    # These knobs make the cap structure-aware and self-escalating:
    #
    #   effective_multiplier = min(structure_multiplier + turn_limit_miss_streak,
    #                              turn_cap_max_multiplier)
    #   final_cap = review_max_turns * effective_multiplier
    #
    # where ``structure_multiplier`` is ``turn_cap_large_file_multiplier`` when
    # any touched file exceeds ``turn_cap_large_file_threshold`` lines, else 1.
    # The miss streak increments on each ``review_verdict_missed`` with reason
    # ``turn_limit_summary_posted`` and resets on a recorded verdict or a fresh
    # packet (new head). After ``max_consecutive_turn_limit_misses`` consecutive
    # turn-limit misses the PR escalates to ``agent:human-needed`` instead of a
    # further identical session. 0 disables the backstop (preserves the
    # pre-fix unbounded retry -- not recommended).
    # Line count above which a touched file triggers the structure multiplier.
    # 0 disables the structure bonus (every diff uses the base cap).
    turn_cap_large_file_threshold: Annotated[int, Typed, NonNeg] = 5000
    # Multiplier applied to ``review_max_turns`` when any touched file exceeds
    # ``turn_cap_large_file_threshold``. Clamped to ``turn_cap_max_multiplier``.
    turn_cap_large_file_multiplier: Annotated[int, Typed, NonNeg] = 2
    # Absolute cap on the effective multiplier (structure bonus + miss
    # escalation combined). Prevents unbounded cap growth on a PR that keeps
    # hitting the turn limit.
    turn_cap_max_multiplier: Annotated[int, Typed, NonNeg] = 3
    # After this many CONSECUTIVE turn-limit misses on one PR, escalate to a
    # human instead of redispatching with a further-raised (but already-maxed)
    # cap. 0 disables the backstop.
    max_consecutive_turn_limit_misses: Annotated[int, Typed, NonNeg] = 3
    # Issue #1445: repo file-size cap (lines). A diff that adds code to a file
    # whose post-diff line count exceeds this cap is a REPORTABLE FINDING in the
    # review packet (the review rubric references this cap generically rather
    # than hardcoding a number). 0 disables the over-cap finding probe -- the
    # rubric prose stays present but no dynamic finding section is rendered.
    # This knob is the cap source the rubric line points at; once issue #1442's
    # high-water-mark line-count ratchet (or its successor structural signal)
    # lands, that source should rebind/replace this value rather than the
    # rubric or probe hardcoding a constant of their own.
    file_size_cap_lines: Annotated[int, Typed, NonNeg] = 0
    # #2090: devin exec-rejection resumes per review session; 0 = off.
    review_exec_rejection_max_resumes: Annotated[int, Typed, NonNeg] = 2


@dataclass(frozen=True)
class InfraBlockedConfig:
    """Classification + escalation knobs for required checks that fail
    because of a fleet-wide infrastructure condition (Actions budget
    exhaustion, runner outage, quota) rather than the PR's code -- issue
    #1383.

    A check matching the structural or annotation signal is classified
    ``infra_blocked`` (see ``checks.is_infra_blocked_check``), excluded from
    the "required checks failed -> dispatch rework" path, and held without
    burning rework attempts. Persistence across ``persistence_passes`` loop
    passes emits exactly ONE operator-facing ``infra_blocked_escalated``
    event per ``escalation_window_minutes`` window -- not one per PR per
    pass -- so a billing outage escalates the infra, not every healthy PR
    on it.

    The annotation substring list lives in config, not code: an operator
    can retune it for a new infra-outage annotation without a deploy. The
    structural signal (zero non-setup steps / instant-fail) is code-based
    and preferred where the Actions API exposes step/timing data.
    """

    #: Master switch. When False, no infra_blocked classification happens
    #: and budget-failed checks fall back to ordinary ``failed`` routing
    #: (the pre-#1383 behavior).
    enabled: Annotated[bool, Typed] = True
    #: Reserved timing threshold. Originally a separate "instant-fail"
    #: signal for jobs whose ``steps`` array the Actions API omitted (a
    #: FAILURE concluding within this many seconds of starting). The
    #: round-2 #1383 review found that gating the missing-``steps`` case
    #: on this threshold was not behavior-preserving vs. the pre-#1383
    #: ``is_infrastructure_failure`` (which returned True for a missing
    #: ``steps`` key unconditionally), so the missing/empty/setup-only
    #: steps case is now classified by ``is_infra_blocked_check``'s
    #: zero-step signal regardless of this value. The field is kept (and
    #: still validated) as a reserved knob so a future timing signal for
    #: a distinct shape can reuse it without a config migration; it
    #: currently has no behavioral effect.
    instant_fail_seconds: Annotated[int, Typed, NonNeg] = 10
    #: Case-insensitive annotation substrings (matched against each
    #: annotation's ``message``) that indicate an infrastructure/billing
    #: block rather than a code failure. Kept in config per issue #1383.
    annotation_patterns: Annotated[tuple[str, ...], Coerced] = (
        "the job was not started",
        "actions budget is preventing further use",
        "no runner matching",
        "usage limit",
    )
    #: Number of loop passes the infra_blocked condition must persist
    #: across before a single operator-facing escalation is emitted (AC3).
    persistence_passes: Annotated[int, Typed, NonNeg] = 3
    #: Window (minutes) during which only one ``infra_blocked_escalated``
    #: event is emitted, regardless of how many PRs are affected (AC3).
    escalation_window_minutes: Annotated[int, Typed, NonNeg] = 60


@dataclass(frozen=True)
class AutoMergeConfig:
    enabled: bool = True
    strategy: str = "squash"
    # Merge with `gh pr merge --admin` — required when the base branch is
    # protected (required reviews/checks) and the operator's gh auth has admin
    # on the repo. Without it, protected-main merges bounce to the operator.
    admin: bool = False
    # Extra flags appended to the `gh pr merge` invocation (e.g., ["--admin"]
    # for single-operator repos, ["--auto"] for merge-queue/auto-merge flows).
    # Placeholder-free passthrough, validated to start with "--". Default empty
    # preserves current behavior. Takes precedence over the legacy `admin` field.
    merge_flags: Annotated[tuple[str, ...], Coerced] = ()
    # Post-merge branch deletion is best-effort and can never abort the
    # merge/label sequence (the local-worktree failure mode seen on one operator host).
    delete_branch: bool = True
    require_approved_review: bool = True
    required_checks: Annotated[tuple[str, ...], CoercedLenient] = ()
    # After this many consecutive approved-but-unmergeable passes, emit a
    # merge_failed_attempt_alarm event and warning. 0 disables the alarm.
    failed_attempt_alarm: Annotated[int, Typed, BoolTolerant] = 3
    # Maximum `gh run rerun` attempts per workflow run id for a required check
    # that is infra-failed (CANCELLED/INFRA_FAILURE/TIMED_OUT -- see
    # checks.classify_infra_failures, issue #841). Once every infra-failing
    # run id for a check has been retried this many times on the current
    # head, the PR escalates to a human instead of retrying forever.
    infra_rerun_attempt_cap: int = 2
    # DD-13: defer an infra rerun (without consuming an attempt)
    # while the repo's oldest queued CI job has waited at least this many
    # seconds, per the freshest runner_allocation event. A rerun adds a full
    # run to a lane that is already queuing. Fails open on missing/stale data.
    # 0 disables (kill switch).
    infra_rerun_backlog_defer_seconds: Annotated[int, Typed, NonNeg] = 900
    # Issue #1383: classification + escalation knobs for required checks
    # that fail because of a fleet-wide infra condition (Actions budget /
    # runner outage) rather than the PR's code. See InfraBlockedConfig.
    infra_blocked: InfraBlockedConfig = field(default_factory=InfraBlockedConfig)
    # Maximum minutes after the PR's last update (updatedAt) to wait for any
    # required check run to appear before routing an approved PR to readiness
    # rework. This catches invisible CI-never-started stalls (mergeStateStatus
    # DIRTY or a missing CI trigger). 0 disables the guard.
    readiness_no_ci_minutes: Annotated[int, Typed, NonNeg] = 15
    # Maximum minutes after the PR's last update (updatedAt) to wait before
    # querying GitHub Actions directly to distinguish "CI never created a run
    # for this head" from "CI is pending" when the janitor gate reports
    # required checks missing. Unlike readiness_no_ci_minutes (which only
    # gates the post-approval merge_ready path), this applies to any PR
    # blocked pre-review by the janitor gate. 0 disables the guard.
    ci_run_never_created_grace_minutes: Annotated[int, Typed, NonNeg] = 5
    # Strategy controlling which open agent PRs are rebased after a
    # successful ship-it merge.
    #
    # - "front_of_train" (default): merge-train mode — only update the head
    #   of the approved queue, so a single merge step causes at most one CI
    #   reset on a single-runner train.
    # - "broadcast": update every eligible open tracked PR branch. Intended for
    #   multi-runner setups where parallel CI runs are available. PRs whose
    #   current review decision is request_changes, escalated, or blocked are
    #   still skipped.
    # - "off": never update open PR branches.
    update_branch_strategy: Annotated[str, NotNull] = "front_of_train"
    # Legacy alias for update_branch_strategy. Kept for backward compatibility.
    # When set, it is normalized and mapped to update_branch_strategy.
    #   true / "all"  -> "broadcast"
    #   "next"        -> "front_of_train"
    #   false / "off" -> "off"
    update_open_prs: str | bool | None = None
    # When True, merge_ready verifies that a PR's merge-base is the current
    # tip of its base branch before merging. If the base has moved ahead of the
    # PR (e.g. a prior merge in the same train), the merge is deferred and a
    # merge_deferred_stale_base event is recorded. Operators may set False to
    # restore the legacy behavior that trusts mergeStateStatus only.
    require_current_base: bool = True
    # Aviator MergeQueue handoff (task #10). When set, an approved+green PR is
    # labeled with this string INSTEAD of being self-merged by the
    # orchestrator; Aviator's queue picks up the label and merges
    # asynchronously. State records status="mergequeue" (never "merged") so
    # the merge_ready idempotency short-circuit does not fire; the existing
    # reconcile.py merged_outside_orchestrator drift path already reconciles
    # status to "merged" (+ label transition) once GitHub reports the PR
    # merged, so no new post-merge bookkeeping is added here. Default None
    # preserves today's self-merge behavior byte-for-byte.
    mergequeue_label: Annotated[str | None, Typed, NonEmpty] = None
    # TIS-CW-7: Aviator's skip-line label (``merge_rules.labels.skip_line`` in the
    # repo's ``.aviator/config.yml``). The hand-off adds it, before
    # ``mergequeue_label``, to a PR whose linked issue carries
    # ``<labels.priority_prefix>critical``, so Aviator queues it at the front.
    # Only the hand-off reads it, so it does nothing unless ``mergequeue_label``
    # is set. ``null`` is the kill switch.
    mergequeue_skip_line_label: Annotated[str | None, Typed, NonEmpty] = "mergequeue-skip-line"
    # Issue #1194: GitHub account login of the merge-queue bot (e.g.
    # "aviator-app[bot]") whose branch sync-merges the #502 unauthorized-merge
    # tripwire may recognize as approval-covered. Deployment config, not
    # business logic — no bot literal is hardcoded anywhere. Default None
    # disables the recognition entirely: every approved-head mismatch keeps
    # firing exactly as before, so the control's failure mode is unchanged
    # until an operator names the bot.
    queue_bot_login: Annotated[str | None, Typed, NonEmpty] = None
    # Issue #1401: time-in-mergequeue watchdog. When a PR has carried the
    # Aviator ``mergequeue`` label for more than this many hours with no head
    # movement (Aviator never rebased it) and no merge, reconcile escalates it
    # to a human instead of re-evaluating it forever. The per-pass
    # ``consecutive_failed_merge_attempts`` counter is a one-shot alarm that
    # resets on any can_merge pass, so a PR alternating can_merge true/false --
    # or one Aviator itself keeps failing -- is invisible after its first
    # alarm. This knob is the independent time-in-queue bound. 0 disables the
    # time-based trigger (the Aviator-failure trigger below is independent of
    # it). The companion Aviator-failure trigger (mergequeue + Aviator
    # ``blocked`` + aviator/checks completed-failure) is unconditional when
    # ``mergequeue_label`` is set -- it is a definitive "Aviator will not merge
    # this" signal, not a heuristic, so it does not need a time floor.
    mergequeue_wedge_hours: Annotated[float, Typed, NonNeg] = 24.0
    # Issue #2743: bound on mergequeue label re-adds after Aviator reverts the
    # queue at the SAME PR head (the #2649 loop: every queue-branch failure
    # strips the label, the next pass re-adds it, and queue CI burns another
    # run). After this many same-head reverts the pass refuses the re-add,
    # routes the PR to rework with the queue-branch failure as evidence, and
    # emits ``mergequeue_requeue_capped``; reconcile's stale-blocked lane
    # honours the same bound so it cannot re-add behind the cap's back. A new
    # head SHA gets a fresh budget. 0 disables the gate (counting continues).
    mergequeue_requeue_cap: Annotated[int, Typed, NonNeg] = 3
    # Issue #2763: respect an outstanding human block. The merge lane approves
    # on the fleet's own verdict only; a human "request changes" (a formal
    # ``reviewDecision == CHANGES_REQUESTED`` review, or -- for the single-
    # account case, where a PR author cannot formally request changes on their
    # own PR -- a verdict comment) used to be invisible to it. When True, the
    # merge-path hold (evaluated lazily, only when a hand-off/merge is about to
    # happen, so a normal pass adds no GitHub call) holds the PR: no
    # ``mergequeue`` label, no merge, no escalation, and it self-clears when the
    # signal clears. Comments carrying the orchestrator-generated marker are
    # the fleet's own, and comments by GitHub App/bot accounts are not a
    # human's; neither is ever read as a human verdict. Unreadable
    # comments fail closed (hold). Ships ON; False is the kill switch.
    honor_human_block: bool = True
    # Case-insensitive patterns deciding the newest non-fleet, non-bot verdict comment.
    # The defaults match the marker form (``<!-- review-verdict: request-changes -->``
    # / ``<!-- review-verdict: approved -->``) and the plain ``**Verdict: request
    # changes.**`` / ``Verdict: approved`` text sessions already post.
    human_block_request_changes_pattern: Annotated[str, Typed, NonEmptyRaw, Regex] = (
        r"<!--\s*review-verdict:\s*request-changes\s*-->|\bverdict:\**\s*request[ -]changes\b"
    )
    human_block_approved_pattern: Annotated[str, Typed, NonEmptyRaw, Regex] = (
        r"<!--\s*review-verdict:\s*approved\s*-->|\bverdict:\**\s*approved\b"
    )
    # Issue #2666: cadence (minutes) of the wedged-aggregate self-heal lane. A
    # required check (``required_checks``) on a ``mergequeue``-labelled PR or a
    # queue-bot draft that GitHub killed at its ``timeout-minutes`` (a wedged
    # runner) is re-run once per workflow run with ``gh run rerun --failed``;
    # see ``aggregate_job_heal``. Ships ON; ``0`` is the kill switch. The lane
    # reads REST only (one open-PR list plus one check-run read per candidate per
    # tick), so the cadence, not the GraphQL budget, bounds its cost.
    aggregate_heal_interval_minutes: Annotated[int, Typed, NonNeg] = 3

    def __post_init__(self) -> None:
        legacy_to_strategy = {
            "next": "front_of_train",
            "all": "broadcast",
            "off": "off",
        }
        strategy_to_legacy = {
            "front_of_train": "next",
            "broadcast": "all",
            "off": "off",
        }

        # If the legacy alias is set, normalize it and derive the canonical
        # strategy from it. This preserves existing config files and tests.
        raw_legacy = self.update_open_prs
        if raw_legacy is not None:
            if isinstance(raw_legacy, bool):
                legacy_value = "all" if raw_legacy else "off"
            elif isinstance(raw_legacy, str):
                legacy_value = raw_legacy.lower()
                if legacy_value not in legacy_to_strategy:
                    raise FieldError(
                        "update_open_prs", "'all', 'next', 'off', or a boolean", raw_legacy
                    )
            else:
                raise FieldError("update_open_prs", "string or bool", raw_legacy, "type")
            object.__setattr__(self, "update_open_prs", legacy_value)
            object.__setattr__(self, "update_branch_strategy", legacy_to_strategy[legacy_value])
        else:
            raw_strategy = self.update_branch_strategy
            if isinstance(raw_strategy, bool):
                strategy = "broadcast" if raw_strategy else "off"
            elif isinstance(raw_strategy, str):
                strategy = raw_strategy.lower()
            else:
                raise FieldError("update_branch_strategy", "string or bool", raw_strategy, "type")
            if strategy not in strategy_to_legacy:
                raise FieldError(
                    "update_branch_strategy",
                    "one of 'front_of_train', 'broadcast', 'off'",
                    self.update_branch_strategy,
                )
            object.__setattr__(self, "update_branch_strategy", strategy)
            object.__setattr__(self, "update_open_prs", strategy_to_legacy[strategy])

        # Normalizations (not rules): the label/login thread verbatim into
        # `gh pr edit --add-label <label>` / a commit-author comparison, so surrounding
        # whitespace must not survive; the wedge window is stored as a float.
        for name in ("mergequeue_label", "mergequeue_skip_line_label", "queue_bot_login"):
            value = getattr(self, name)
            if isinstance(value, str):
                object.__setattr__(self, name, value.strip())
        if isinstance(self.mergequeue_wedge_hours, (int, float)):
            object.__setattr__(self, "mergequeue_wedge_hours", float(self.mergequeue_wedge_hours))

    def validate(self, config: OrchestratorConfig) -> None:
        """Cross-field rules, run once the whole config exists."""
        if self.require_current_base and self.update_branch_strategy == "off":
            raise FieldError(
                "require_current_base",
                "false when update_branch_strategy is 'off' (a permanent merge deadlock: the "
                "base must be current but the branch is never synced); set "
                "require_current_base: false, or update_branch_strategy to 'front_of_train' "
                "or 'broadcast'",
                self.require_current_base,
            )
        # Each flag must start with "--" and must not be one the orchestrator manages
        # itself (strategy flags merge_pr appends; branch deletion is handled separately).
        # Normalize by splitting on '=' to catch --flag=value forms.
        for i, flag in enumerate(self.merge_flags or ()):
            if not str(flag).startswith("--"):
                raise FieldError(f"merge_flags[{i}]", "flag starting with '--'", flag)
        for i, flag in enumerate(self.merge_flags or ()):
            if str(flag).split("=", 1)[0] in ORCHESTRATOR_MANAGED_MERGE_FLAGS:
                raise FieldError(f"merge_flags[{i}]", "flag not managed by the orchestrator", flag)


@dataclass(frozen=True)
class PreflightConfig:
    """Thresholds and fatal/non-fatal classification for ``preflight.py``'s
    five host-precondition checks (issue #1363; fifth check #1950). Defaults
    match the issues' explicit design: disk_floor, venv_identity, and
    git_identity are fatal (refuse the pass); clock_sanity and
    config_freshness are non-fatal tripwires (emit an event, pass proceeds).
    Never hardcode these values at a call site -- read them from here so an
    operator can retune per host without a code change.
    """

    #: Minimum free disk space, in GB, on each volume hosting state_dir/repo
    #: root. Below this, disk_floor fails. 2026-08-19 outage: C: hit 0 bytes
    #: free; a refusal here replaces 8 noisy aborted passes with one.
    disk_floor_gb: Annotated[int, Typed, NonNeg] = 10
    disk_floor_fatal: Annotated[bool, Typed] = True
    #: Bound (hours) on state.json's age before clock_sanity flags it as
    #: stale/skewed. A negative age (state.json mtime in the future) always
    #: flags regardless of this bound.
    clock_max_skew_hours: Annotated[float, Typed, NonNeg] = 48.0
    clock_sanity_fatal: Annotated[bool, Typed] = False
    venv_identity_fatal: Annotated[bool, Typed] = True
    config_freshness_fatal: Annotated[bool, Typed] = False
    #: Fatal by default (issue #1950): a repo-local ``user.email``/
    #: ``user.name`` override that differs from the global identity makes
    #: every commit in every worktree of the managed checkout carry the
    #: bogus identity -- exactly the misattribution this check exists to
    #: stop, so the pass refuses rather than dispatching through it. Set
    #: false on a host that deliberately pins a per-repo commit identity.
    git_identity_fatal: Annotated[bool, Typed] = True


@dataclass(frozen=True)
class RuntimeConfig:
    state_dir: str = layout.DEFAULT_STATE_DIR
    # Preflight gate thresholds (issue #1363) -- see PreflightConfig.
    preflight: PreflightConfig = field(default_factory=PreflightConfig)
    # Repo-local template dir searched before the package defaults. Relative
    # paths resolve against the consumer repo root.
    prompts_dir: str | None = None
    # Literal substrings matched against the last 2KB of worker logs to detect
    # genuine provider rate-limit/throttle conditions (retryable after a
    # cooldown). Extend via config instead of editing code.
    #
    # Issue #260 (corrected premise): "A tool was rejected by the user" was
    # originally included here, but it is the Devin CLI's own surfacing of a
    # PreToolUse hook block (a hard, non-transient failure), not a provider
    # throttle condition — see PostMortemConfig.signature_rules'
    # worker_blocked rule, which owns that signature instead. Do not re-add
    # it here: retry semantics (throttled_until, hot redispatch after
    # cooldown) are wrong for a hook block.
    throttle_error_markers: Annotated[tuple[str, ...], Typed] = (
        "Reached overall message rate limit",
        "rate limit",
        "too many requests",
        "usage limit",
        # Claude Code CLI's own account-level session-limit phrasing (observed
        # 2026-07-21 verbatim as "You've hit your session limit · resets
        # 4:40pm (America/Los_Angeles)"). Distinct wording from "rate limit"/
        # "usage limit" above, so it silently fell through _classify_session_
        # failure's marker match and every downstream reap path: reviewer
        # workers that died on this message got no throttled_until cooldown
        # and were relaunched straight into the same limit every stale-claim
        # interval (a sibling repo's PRs #1342/#1343/#1344/#1346 stuck 5.5-20+
        # hours in a redispatch loop before this was added).
        "hit your session limit",
    )
    # Narrow marker set for the reviewer session-limit reclassification in
    # _extract_review_session_summary (issue #651/#652). Unlike
    # throttle_error_markers — which includes generic substrings like "rate
    # limit" / "usage limit" appropriate for WORKER process log tails (workers
    # don't produce analysis prose) — this list contains only the CLI's own
    # specific session-limit death message phrasing. Reviewer sessions DO
    # produce analysis prose, and a tee'd claude-code reviewer launch writes
    # log_path and events_path byte-identically (claude_code.py; the opencode
    # review path never tees and uses its own digest instead) — so any marker
    # matched against that log tail is also matched against the parsed
    # assistant text. Generic markers would false-positive on legitimate
    # review commentary about rate-limit/quota code (this codebase's domain),
    # silently reclassifying real review work as launch failures and
    # defeating the #583 rollback guard this reclassification exists to
    # protect. The specific "hit your session limit" phrasing is the CLI's own
    # death message, not a domain term, so it is safe to match against
    # reviewer text. Extend via config when a new session-limit phrasing is
    # observed.
    session_limit_markers: Annotated[tuple[str, ...], Typed] = ("hit your session limit",)
    # Prose fallback markers for provider quota exhaustion (issue #1684).
    # The PRIMARY quota signal is the structured JSON trailer —
    # "cognition.ai/errorKind": "resource_exhausted" — matched structurally
    # in ``throttle_signatures.match_quota_tail``, so provider wording
    # changes cannot defeat it. These markers are the fallback for tails
    # with no trailer (older provider messages, other CLIs). They are
    # deliberately period-agnostic: the live Devin message says "weekly
    # usage quota has been exhausted", and the historical pattern that
    # keyed on the literal word "daily" went silent the week the provider
    # changed the sentence (2026-09-17, PR #1595 — three reviewer launches
    # burned the review-attempt cap). Extend via config when a new quota
    # phrasing is observed, never by re-pinning the period word.
    quota_error_markers: Annotated[tuple[str, ...], Typed] = (
        "usage quota has been exhausted",
        "quota exceeded",
        "usage limit",
        # opencode run: OpenCode Go / Zen limit types (error JSON responseBody).
        "GoUsageLimitError",
        "FreeUsageLimitError",
    )
    # Bounded retry for transient GitHub API failures (TLS blips, connection
    # resets, gateway 5xx, secondary rate limits, etc.) in GitHub.run().
    # These knobs apply fleet-wide; keep them in RuntimeConfig so GitHub stays
    # a frozen value object with no mutable state.
    gh_max_retries: Annotated[int, Typed, BoolTolerant] = 3
    gh_retry_base_seconds: Annotated[float, Typed, BoolTolerant] = 1.0
    # Wall-clock ceiling on a single `gh` invocation. Without it a hung gh
    # process blocks the orchestrator loop pass forever: the pass never
    # completes, the supervisor's staleness watchdog eventually kills the
    # child, and every PR waiting on merge_ready stalls until a human
    # intervenes (observed 2026-08-05, loop pass 0636dca635de). Retries do not
    # help a call that never returns — only a timeout converts the hang into a
    # failure the existing retry/next-pass machinery can absorb.
    #
    # Lowered from 120.0 to 30.0 (issue #1833, follow-up to the #1832
    # overnight outage): TLS handshake timeouts and 120s gh timeouts, retried
    # serially across many calls, stretched a single fleet pass past 90
    # minutes. A connect/handshake/DNS failure or a genuine hang should fail
    # fast at 30s, not tie up a retry attempt for two minutes. Calls with a
    # legitimately long response (large paginated lists) use
    # gh_long_call_timeout_seconds instead via GitHub.run(long_call=True).
    gh_timeout_seconds: Annotated[float, Typed, Positive] = 30.0
    # Budget for calls known in advance to be legitimately long-running --
    # large paginated issue/PR list and search responses -- as opposed to
    # gh_timeout_seconds' fail-fast default above (issue #1833).
    gh_long_call_timeout_seconds: Annotated[float, Typed, Positive] = 120.0
    # Per-pass circuit breaker for gh transport-class failures (issue #1833).
    # Ships enabled by default with sensible thresholds (owner directive: no
    # default-off knobs) -- this section exists to retune or disable it, not
    # to opt in. See GhCircuitBreakerConfig for the field-level rationale.
    gh_circuit_breaker: GhCircuitBreakerConfig = field(default_factory=GhCircuitBreakerConfig)
    # Issue #1834: pooled stdlib HTTP transport for the high-volume `gh api`
    # REST-GET/graphql read shapes, behind the same `GitHub.run()` seam.
    # Ships enabled by default (owner directive: no default-off knobs) --
    # "gh" is a kill-switch value for reverting a single repo to the
    # subprocess-only path, not an opt-in. A `GitHub` constructed without a
    # `RuntimeConfig` also uses HTTP (ADR-0006).
    gh_transport: Annotated[str, Typed, OneOf("http", "gh")] = "http"
    # cw#1273: outer retry for `gh pr create` specifically, layered on top of
    # GitHub.run()'s inner pre-connection-only retry above. The inner retry's
    # ~7s default span is far shorter than the ~45s TLS blips observed on
    # this host, and mutations are deliberately excluded from the inner
    # retry's post-send-failure case (at-most-once semantics) -- see
    # pr_create_retry.py's module docstring for the composition rationale.
    # `pr_create_retry_max_attempts` additional attempts follow the first on
    # failure (mirrors `gh_max_retries`'s "N retries, N+1 total tries"
    # naming); backoff before retry n is `pr_create_retry_base_seconds *
    # (3 ** (n - 1))` -- 10s/30s/90s with the defaults.
    pr_create_retry_max_attempts: Annotated[int, Typed, BoolTolerant] = 3
    pr_create_retry_base_seconds: Annotated[float, Typed, BoolTolerant] = 10.0
    # Pre-emptive GraphQL rate-limit guard. Before starting quota-heavy phases
    # (mop-up sweeps, merged-PR listings), GitHub.check_graphql_rate_limit()
    # verifies ``resources.graphql.remaining`` from ``gh api rate_limit`` is at
    # least this value. Set to 0 to disable the guard.
    graphql_rate_limit_threshold: Annotated[int, Typed, BoolTolerant, NonNeg] = 1500
    # Issue #2442: the fleet-wide GraphQL budget governor. The threshold above
    # is the first reserve (reconcile, drift, review reaps defer below it);
    # dispatch scans and probes defer below ``graphql_scan_reserve``; everything
    # but merge, label writes and the unauthorized-merge tripwire defers below
    # ``graphql_floor_reserve``. ``github_budget_governor: false`` restores the
    # per-client budget, plain retries and the single threshold.
    graphql_scan_reserve: Annotated[int, Typed, BoolTolerant, NonNeg] = 800
    graphql_floor_reserve: Annotated[int, Typed, BoolTolerant, NonNeg] = 300
    github_budget_governor: Annotated[bool, Typed] = True
    # Longest a call waits for a primary rate-limit reset before it is deferred.
    gh_primary_limit_max_wait_seconds: Annotated[float, Typed, BoolTolerant, NonNeg] = 30.0
    # Bounded in-memory event ring for state.json. A larger cap costs only a
    # few hundred KB of JSON and preserves far more diagnostic history when a
    # single sweep emits repetitive events. Tuned via config (issue #525).
    event_ring_size: Annotated[int, Typed, AtLeastOne] = 2000
    # Issue #2195: directories (relative paths resolve against the repo root)
    # holding interactive operator session worktrees -- Claude Code puts them
    # under ``.claude/worktrees``. Foreign-checkout adoption refuses any
    # worktree that resolves under one: an interactive session writes no
    # ``.charlie-writer.json`` marker, so the marker gate cannot see it. On by
    # default; set to ``[]`` to restore marker-only adoption gating.
    operator_worktree_roots: Annotated[tuple[str, ...], Typed, NotNull] = (".claude/worktrees",)
    # Extra safety margin added to provider-reported rate-limit reset times
    # when computing the ``throttled_until`` defer deadline. Provider reset
    # estimates are floors, not guarantees; dispatching at T+0 races the
    # provider's actual reset. Default 90 seconds.
    throttle_resume_margin_s: Annotated[int, Typed, BoolTolerant, NonNeg] = 90
    # Issue #1088: max escalated issues the label self-heal sweep will verify
    # against GitHub in a single pass. The bound is mandatory, not defensive.
    # Every subject whose ``label_error`` key is absent costs one live
    # ``issue_view`` call, and measured at the time of the fix *every* escalated
    # subject was in that arm -- 8 in charlie-work and 49 in the sibling repo. Sweeping
    # all 57 in one pass would add ~57 sequential ``gh`` subprocess calls to a
    # loop pass that is shared sequentially between both repos, which is the
    # starvation mechanism of #1078. Bounding converges over a handful of passes
    # instead of one long burst; verified subjects are then free forever (their
    # ``label_error`` is None, which costs a dict lookup and no API call). Set
    # to 0 for unlimited.
    escalated_label_repair_max_per_pass: Annotated[int, Typed, NonNeg] = 10
    # Issue #1372: grace period (in days) after which a stale fleet registry
    # entry (repo_root no longer exists) is pruned from fleet.json. A stale
    # entry is skipped every pass and reported separately so one corpse cannot
    # degrade fleet-wide tooling; after this many days without a successful
    # touch_repo (last_seen older than the grace period), it is pruned under
    # state_lock. Set to 0 to disable pruning (stale entries are skipped but
    # never removed).
    fleet_registry_stale_grace_days: Annotated[int, Typed, NonNeg] = 7
    # Issue #1463: freshness window (seconds) for the per-repo status-snapshot
    # cache. The loop pass writes ``status()``'s result to
    # ``status-snapshot.json`` at the end of every pass; ``fleet status --json``
    # serves from that snapshot (lock-free, no GitHub API calls) when it is
    # younger than this TTL, falling back to a live computation when stale.
    # Default 900s (15 min) comfortably exceeds the observed healthy loop-pass
    # cadence (median ~10.4m) so a running supervisor always produces a fresh
    # snapshot before the previous one expires. Set to 0 to disable caching
    # (always compute live).
    status_snapshot_ttl_seconds: Annotated[int, Typed, NonNeg] = 900
    # Issue #1976: quiet window (days) the fleet config-retirement sweep
    # requires before marking a deprecated key's removal issue Ready. The
    # sweep records the first pass on which the key was absent from every
    # config layer of every registered repo and acts only once that
    # observation is this many days old -- a single clean sample is not
    # enough, because a repo that still sets the key but has not run a pass
    # lately is still a user. Reappearance resets the window.
    config_retirement_quiet_days: Annotated[float, Typed, NonNeg] = 7


# Shared default for every Claude Code model field this refactor touches
# (ReviewerRoleConfig.model, and claude_code.py's read-site fallback for an
# empty worker/reviewer model pin) so they cannot silently drift apart --
# CLAUDE.md's "no hardcoded lists" rule applied to a scalar default instead
# of a list.
_DEFAULT_CLAUDE_MODEL: str = "claude-sonnet-5-5"


@dataclass(frozen=True)
class DevinConfig:
    # Empty string means "derive from runtime.state_dir" (layout.py's
    # session_manifest_default/session_results_default) rather than a fixed
    # literal -- see paths.resolved_layout, the single place that resolves
    # this sentinel.
    session_manifest: str = ""
    session_results: str = ""
    dispatch_command: Annotated[
        str | tuple[str, ...], CommandTemplate({"prompt_path", "issue_number", "branch"})
    ] = ""
    command_timeout_seconds: int = 300
    # devin-shell adapter: sidecar JSON + per-session logs live here. Empty
    # string means "derive from runtime.state_dir" (layout.sessions_dir_default)
    # -- see paths.resolved_layout.
    sessions_dir: str = ""
    # devin-shell launch command; empty means devin_shell.DEFAULT_COMMAND_TEMPLATE.
    # Placeholders: {prompt_path} {issue_number} {branch} {model_args}.
    shell_command: Annotated[
        tuple[str, ...],
        CommandTemplate({"prompt_path", "issue_number", "branch", "model_args"}),
    ] = ()
    # devin-shell worker model; empty string means CLI default. When set,
    # injects "--model <value>" into the rendered command via {model_args}.
    worker_model: str = ""
    # Relative to the consumer repo root; junctioned into each worktree so
    # workers share one venv. Disabled by default (issue #112): a devin-shell
    # worker has a full shell and can run uv sync, which would rewrite the
    # shared venv's editable-install .pth to point at the worktree, causing
    # other worktrees to silently import that worktree's code. Set a relative
    # path to opt back into the shared-venv junction; None keeps each worktree
    # isolated.
    venv_source: str | None = None
    # Extra environment variables merged over the orchestrator's env in every
    # devin-shell worker's launch process. Primary use: bound local test
    # parallelism on a shared host — set PYTEST_XDIST_AUTO_NUM_WORKERS to cap
    # `pytest -n auto` at the launch boundary (so K concurrent workers stay
    # near one xdist worker per core instead of oversubscribing into swap)
    # WITHOUT editing the suite's pyproject addopts — CI never sees this var,
    # so it keeps full parallelism. A non-mapping value is rejected with
    # ConfigError at load; values -> str.
    #
    # Merge order: worker_env is merged AFTER sanitize_env, so operator-provided
    # values override sanitized keys (e.g., worker_env={"VIRTUAL_ENV": "/path"}
    # reintroduces VIRTUAL_ENV even though sanitize_env strips it). This is
    # intentional: explicit operator overrides win over sanitization.
    worker_env: Annotated[dict[str, str], Coerced] = field(default_factory=dict)


@dataclass(frozen=True)
class ClaudeCodeConfig:
    """Settings for the claude-code worker/reviewer harness (worker.harness:
    claude-code / reviewer.harness: claude-code). The model launched under
    this harness is ``worker.model``/``reviewer.model`` -- see
    ``WorkerRoleConfig``/``ReviewerRoleConfig`` -- not a field here; every
    worker/reviewer launch pins ``--model`` explicitly from the resolved
    role config (claude_code._apply_model_pin), falling back to
    ``_DEFAULT_CLAUDE_MODEL`` only when the role's own model is unset. This
    keeps a single source of truth instead of an ambient `claude` CLI
    session's last `/model` choice leaking into headless fleet dispatch
    (2026-07-22 outage: exactly that leak stalled every PR review fleet-wide
    with zero backoff signal since the error didn't match the
    quota-exhaustion classifier).
    """

    # Effort level pinned via ``--effort`` on every worker/reviewer launch —
    # see claude_code._apply_effort_pin. Empty string means no pin (the CLI
    # uses its default effort). Mirrors the model pin: prevents ambient CLI
    # state from leaking into headless fleet sessions.
    effort: Annotated[str, Typed] = ""
    # Empty means claude_code.DEFAULT_COMMAND_TEMPLATE; the rendered worker
    # prompt is fed via stdin unless the template names {prompt_path}.
    command: Annotated[
        tuple[str, ...], CommandTemplate({"prompt_path", "issue_number", "branch"})
    ] = ()
    # None -> the host I/O volume when the ci-fleet manifest names one (see
    # host_io_worker), else <state_dir>/worktrees. An explicit value always wins.
    worktrees_dir: str | None = None
    # Kill switch for host_io_worker: False keeps worker worktrees and the uv
    # cache off the host I/O volume even when its manifest is valid.
    host_io_worktrees: Annotated[bool, Typed] = True
    # Disabled by default: a claude-code worker has a full agentic shell and
    # can run uv sync, which would rewrite the shared venv's editable install
    # metadata to point at the worktree (issue #274). Setting a relative path
    # re-enables the legacy shared-venv junction; None disables it.
    venv_source: str | None = None
    # Extra environment variables merged over the orchestrator's env in every
    # worker's launch process. Primary use: bound local test parallelism on a
    # shared host — set PYTEST_XDIST_AUTO_NUM_WORKERS to cap `pytest -n auto` at
    # the launch boundary (so K concurrent workers stay near one xdist worker
    # per core instead of oversubscribing into swap) WITHOUT editing the suite's
    # pyproject addopts — CI never sees this var, so it keeps full parallelism.
    # See docs/RUNBOOK.md "Local host saturation ceiling (claude-code adapter)".
    # A non-mapping value is rejected with ConfigError at load; values -> str.
    #
    # Merge order: worker_env is merged AFTER sanitize_env, so operator-provided
    # values override sanitized keys (e.g., worker_env={"VIRTUAL_ENV": "/path"}
    # reintroduces VIRTUAL_ENV even though sanitize_env strips it). This is
    # intentional: explicit operator overrides win over sanitization.
    worker_env: Annotated[dict[str, str], Coerced] = field(default_factory=dict)
    # Ship ON (issue #2814): tee Claude Code's --output-format stream-json to a
    # separate events.jsonl file. With the tee, the worker launch command is
    # extended with --output-format stream-json --verbose and the structured
    # JSONL output is written to issue-<n>.events.jsonl (and into) the sidecar
    # log stream-side, so signal 3's log mtime and the real-activity probe's
    # events.jsonl source both see live activity while the session reads and
    # plans. This enables downstream parsing of tool_call_count, turn_count,
    # tokens, and cost_usd for tripwires and progress reporting. The tee is the
    # default; ``tee_stream_json: false`` in config is the kill switch and
    # restores the pre-#2814 behaviour (plain-text log, no events.jsonl).
    tee_stream_json: bool = True
    # Issue #2836: tool allowlist pinned via ``--tools`` on every worker
    # launch (comma-separated tool names). Empty string is the kill switch:
    # no ``--tools`` flag is added and the CLI default tool set applies —
    # which re-reads tens of thousands of unused tool-schema tokens on every
    # API call (Artifact/Skill/Workflow/Agent etc. measured ~57k-65k first-
    # call context vs ~17k allowlisted) and inherits the operator's whole
    # interactive tool surface a prompt injection could reach.
    worker_tools: Annotated[str, Typed] = "Bash,Read,Edit,Write,Grep,Glob,Monitor,TaskStop"
    # Issue #2836: same pin for reviewer sessions (read-only reviews need far
    # fewer tools). Empty string = kill switch, CLI default applies.
    reviewer_tools: Annotated[str, Typed] = "Bash,Read,Grep,Glob,Write"
    # Issue #2836: when true (the default), worker/reviewer launches append
    # ``--strict-mcp-config --mcp-config {"mcpServers":{}}`` (no MCP servers)
    # and ``sanitize_env`` sets ``ENABLE_CLAUDEAI_MCP_SERVERS=false`` so
    # claude.ai connectors never load in a headless session. This strips the
    # operator's user-scope MCP servers (GitHub remote MCP *write* tools,
    # Gmail, Drive, ...) from sessions that read attacker-controlled issue
    # text under ``bypassPermissions`` — the ``gh`` CLI in Bash covers every
    # read they actually make. ``false`` restores ambient MCP loading.
    isolate_mcp: Annotated[bool, Typed] = True


@dataclass(frozen=True)
class ApiProviderConfig:
    """Pricing and endpoint description for one Anthropic-compatible API provider.

    ``api_key_env`` is the *name* of the environment variable that holds the key;
    the key value never appears in config. ``cached_input_usd_per_mtok`` defaults
    to ``0.0`` for providers that do not advertise a cached-input discount.
    """

    base_url: Annotated[str, Typed, NonEmptyRaw]
    api_key_env: Annotated[str, Typed, NonEmptyRaw]
    model: Annotated[str, Typed, NonEmptyRaw]
    input_usd_per_mtok: Annotated[float, Typed]
    output_usd_per_mtok: Annotated[float, Typed]
    cached_input_usd_per_mtok: Annotated[float, Typed, NotNull] = 0.0


@dataclass(frozen=True)
class ApiBudgetConfig:
    """Per-session and aggregate spending caps for the api-worker adapter.

    ``max_usd_per_session`` of ``0.0`` disables per-session enforcement. The
    remaining defaults are conservative starting values for paid-API usage.
    """

    max_usd_per_session: Annotated[float, Typed, NonNeg, NotNull] = 0.0
    preflight_reserve_usd: Annotated[float, Typed, NonNeg, NotNull] = 1.0
    max_usd_per_day: Annotated[float, Typed, NonNeg, NotNull] = 5.0
    lifetime_usd: Annotated[float, Typed, NonNeg, NotNull] = 15.0


@dataclass(frozen=True)
class ApiWorkerConfig:
    """Registry-backed config for the api-worker adapter.

    ``enabled`` defaults to ``False`` so an absent config block is a no-op. When
    ``enabled`` is ``True``, ``provider`` must name a key in ``providers`` and the
    selected provider must have a non-empty ``api_key_env``, positive input/output
    pricing, and non-negative cached-input pricing.
    ``providers`` is exposed as an immutable view so the registry cannot be
    mutated after config load.
    """

    enabled: Annotated[bool, Typed] = False
    provider: Annotated[str, Typed] = ""
    max_concurrent_sessions: Annotated[int, Typed, NonNeg] = 1
    providers: Annotated[Mapping[str, ApiProviderConfig], NotNull] = field(
        default_factory=lambda: MappingProxyType({})
    )
    budget: ApiBudgetConfig = field(default_factory=ApiBudgetConfig)
    worker_template: Annotated[str, Typed] = "worker_claude_code.md"
    rework_template: Annotated[str, Typed] = "rework.md"

    def __post_init__(self) -> None:
        # Normalize to an immutable mapping view once at the boundary.
        if not isinstance(self.providers, MappingProxyType):
            providers_dict: dict[str, ApiProviderConfig] = {}
            for name, cfg in self.providers.items():
                if isinstance(cfg, ApiProviderConfig):
                    providers_dict[str(name)] = cfg
                elif isinstance(cfg, dict):
                    providers_dict[str(name)] = ApiProviderConfig(**cfg)
                else:
                    raise ConfigError(
                        f"api_worker.providers[{name!r}] must be a mapping of "
                        f"ApiProviderConfig values, got {type(cfg).__name__}"
                    )
            object.__setattr__(self, "providers", MappingProxyType(providers_dict))

    def validate(self, config: OrchestratorConfig) -> None:
        """Cross-field rules: an enabled api worker needs a usable selected provider."""
        if not self.enabled:
            return
        if not self.provider:
            raise FieldError("provider", "non-empty string when enabled is true", self.provider)
        if self.provider not in self.providers:
            raise FieldError(
                "provider",
                f"a key in providers ({', '.join(sorted(self.providers)) or 'none configured'})",
                self.provider,
            )
        active = self.providers[self.provider]
        base = f"providers.{self.provider}"
        if not active.api_key_env:
            raise FieldError(f"{base}.api_key_env", "non-empty string", active.api_key_env)
        for price_key in ("input_usd_per_mtok", "output_usd_per_mtok"):
            value = getattr(active, price_key)
            if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
                raise FieldError(f"{base}.{price_key}", "> 0", value)
        cached_value = active.cached_input_usd_per_mtok
        if (
            not isinstance(cached_value, (int, float))
            or isinstance(cached_value, bool)
            or cached_value < 0
        ):
            raise FieldError(f"{base}.cached_input_usd_per_mtok", ">= 0", cached_value)


@dataclass(frozen=True)
class WorkerRoleConfig:
    """The designated worker: which harness dispatches fresh/rework issues,
    and which model that harness should use.

    ``harness`` must be one of ``harnesses.WORKER_HARNESSES`` (``devin-shell``
    | ``claude-code`` | ``api`` | ``command`` | ``manual``) -- enforced at the
    top-level ``worker:`` section's ``FieldRules(harness=...)`` annotation on
    ``OrchestratorConfig.worker``, not as field metadata here, because this same
    dataclass is reused for ``rescue.worker``/``rescue.reviewer``, and ``rescue.reviewer``'s own
    documented default harness (``"devin"``) is not a member of that
    frozenset -- a blanket per-instance check would reject that reuse's own
    defaults. ``model`` is harness-specific: empty string means "let the
    harness's own default apply"; ``claude_code.py``'s launch call sites fall
    back to ``_DEFAULT_CLAUDE_MODEL`` when the resolved worker/reviewer model
    is empty and the harness is claude-code.

    Kept intentionally minimal (just harness + model). The design spec's
    example config leaves room for future harness-specific per-role knobs.
    """

    harness: str = "manual"
    # Issue #2117: reject a non-string model at the boundary as a FieldError.
    # Without the ``Typed`` marker the raw value (e.g. ``model: 5``) is stored
    # as-is and later crashes ``role_chain.model_family`` with a bare
    # ``AttributeError`` on ``.strip()`` -- not a ``ConfigError``, so callers
    # that catch ``ConfigError`` keep going. ``model`` is a plain string on
    # every use site of this class (top-level worker and rescue.worker /
    # rescue.reviewer), so the check can live here, on the field itself,
    # unlike ``harness`` which diverges per use site. ``NotNull``: only
    # ``""`` means "harness default"; null stays the crash it always was.
    model: Annotated[str, Typed, NotNull] = ""
    # Issue #2086: role chain, see role_chain.py. ``Verbatim`` because rescue.worker /
    # rescue.reviewer reuse this class and treat ``fallbacks`` as a forbidden key turned
    # away by RescueConfig.validate (issue #2118); the top-level ``worker:`` section opts
    # in with a use-site ``Entries`` (which overrides ``Verbatim``).
    fallbacks: Annotated[tuple[RoleEntry, ...], Verbatim] = ()
    chain = property(chain_of)


@dataclass(frozen=True)
class ReviewerRoleConfig:
    """The designated reviewer: which harness launches PR review sessions,
    which model it uses, and the review-effort A/B experiment knobs.

    ``harness`` must be one of ``harnesses.REVIEWER_HARNESSES``; any other
    value is rejected with ``ConfigError`` at load (the ``OneOf`` field
    metadata below -- issue #1513). ``REVIEWER_HARNESSES`` is derived from the same
    ``harnesses.HARNESS_REGISTRY`` that ``WorkerRoleConfig`` (via
    ``harnesses.WORKER_HARNESSES``) and ``adapters.dispatch_sessions`` (via
    its dispatch table) read -- a harness gains reviewer support by flipping
    one flag in that registry, not by relaxing a check here. This dataclass
    is used exclusively for the single top-level ``config.reviewer`` role
    (unlike ``WorkerRoleConfig``, which is also reused for
    ``rescue.worker``/``rescue.reviewer``), so a blanket per-instance check
    here has no conflicting reuse to worry about.
    """

    harness: Annotated[str, Typed, NotNull, OneOf(*sorted(REVIEWER_HARNESSES))] = "claude-code"
    # Issue #2117: a non-string model is a FieldError here too; without the
    # marker ``reviewer.model: 5`` / ``model: null`` were silently stored and
    # only crashed ``role_chain.model_family`` once the worker side had a
    # known family. The fallbacks entries' ``model`` is checked separately by
    # ``RoleEntry.model`` (role_chain.py).
    model: Annotated[str, Typed, NotNull] = _DEFAULT_CLAUDE_MODEL
    effort: Annotated[str, Typed, NotNull] = ""
    effort_experiment_fraction: Annotated[float, Typed, NotNull, InRange(0.0, 1.0)] = 0.0
    effort_experiment_salt: Annotated[str, Typed, NotNull] = ""
    fallbacks: Annotated[
        tuple[RoleEntry, ...],
        NullIsDefault,
        role_entries(REVIEWER_HARNESSES, allow_effort=True),
    ] = ()  # issue #2086: role chain, see role_chain.py
    chain = property(chain_of)

    def validate(self, config: OrchestratorConfig) -> None:
        """Cross-field rule: a fraction > 0.0 enables the experiment, whose treatment arm IS
        ``effort`` verbatim (``resolve_review_effort`` returns it unmodified). Enabling it
        without a treatment effort would silently make "treatment" mean "no --effort pin at
        all" while "control" still gets ``claude_code.effort`` -- a corrupted, undocumented
        comparison that would run for the life of the experiment with no warning. Fail loud at
        load instead. (Relocated from the deleted
        ``review_dispatch.review_effort_experiment_fraction`` check -- role-config Phase 2.)
        """
        if self.effort_experiment_fraction > 0.0 and not self.effort:
            raise FieldError(
                "effort",
                "a treatment effort string (e.g. 'high') when effort_experiment_fraction is "
                f"{self.effort_experiment_fraction}",
                self.effort,
            )


@dataclass(frozen=True)
class RescueConfig:
    """Bounded strong-model rescue tier (issue #555).

    Inserts exactly one Opus rework attempt + one cross-family (non-Claude)
    review pass between "cheap-worker cap exhausted" and escalating to a
    human. ``enabled`` defaults False so an absent config block is a no-op —
    the same "absent block is a no-op" contract every other optional config
    section in this module follows.

    Only the three verdict-driven caps route through here
    (``max_rework_cycles``, ``max_conflict_rework_attempts``,
    ``max_no_op_rework_attempts``) — infra-driven caps (review-dispatch
    attempt cap, ``DETERMINISTIC_ESCALATION_FAILURE_KINDS``, dispatch-failed
    cap) always escalate straight to a human; a stronger model cannot fix a
    dead session or an unsafe worktree.

    The rescue rework reuses the existing claude-code rework-dispatch path
    (``_dispatch_rework_impl`` → ``adapters.dispatch_sessions`` →
    ``claude_code.launch_claude_worker``) with ``worker.model`` overridden
    to ``worker_model`` for that one dispatch (see
    ``Workflow._rescue_adapter_settings``) — never a parallel launch path.
    ``worker_adapter`` is currently always ``"claude-code"``; kept as an
    explicit field so a future adapter can be wired in by config alone,
    matching the spec's named knobs.

    The rescue review reuses ``rescue_review.run_cross_family_review`` (the
    existing blocking, one-shot cross-family invocation) rather than a new
    polling worker session — ``reviewer_command`` defaults to the standard
    Devin CLI invocation shape; override it only if the rescue tier's
    reviewer harness differs from that default.

    ``worker``/``reviewer`` below are ``WorkerRoleConfig``-typed nested
    equivalents of ``worker_adapter``/``worker_model`` and
    ``reviewer_adapter``/``reviewer_model`` above, parsed directly from
    ``rescue.worker:``/``rescue.reviewer:`` YAML sections. They are not
    synced with the flat fields above -- there was a role-config Phase 1
    dual-accept bridge between the two representations, deleted whole in
    Phase 2 (Track E) since neither ``src/`` nor any test fixture reads
    these nested fields; the flat fields remain the only ones consumed at
    runtime. Both reuse ``WorkerRoleConfig`` (not ``ReviewerRoleConfig``):
    the rescue reviewer legitimately defaults to a non-claude-code harness
    (``"devin"``/``"codex"``) and launches through
    ``rescue_review.run_cross_family_review``, never
    ``claude_code.launch_claude_worker`` -- so ``ReviewerRoleConfig``'s
    claude-code-only harness restriction and its effort/experiment fields
    would both be wrong here.

    Issue #2118: ``fallbacks`` is a forbidden key at both rescue use-sites
    (``validate()`` below). Rescue dispatch consumes only the flat fields
    above -- no consumer reads the nested roles or their ``fallbacks`` --
    so option (a) (parse + ``check_role_chain``) would validate config that
    is never launched, while option (b) (reject the key, like an unknown
    one) matches how rescue dispatch actually consumes roles.
    """

    enabled: Annotated[bool, Typed] = False
    worker_adapter: Annotated[str, Typed] = "claude-code"
    worker_model: Annotated[str, Typed] = "claude-opus-5-5"
    reviewer_adapter: Annotated[str, Typed] = "devin"
    reviewer_model: Annotated[str, Typed] = "codex"
    # Standard Devin CLI invocation shape -- override only if the rescue
    # tier's reviewer harness differs from that default.
    reviewer_command: Annotated[
        str | tuple[str, ...], CommandTemplate({"prompt_path", "model"})
    ] = (
        "devin",
        "--model",
        "{model}",
        "-p",
        "--prompt-file",
        "{prompt_path}",
    )
    reviewer_timeout_seconds: Annotated[int, Typed, NonNeg] = 300
    worker: Annotated[WorkerRoleConfig, LenientMapping] = field(
        default_factory=lambda: WorkerRoleConfig(harness="claude-code", model="claude-opus-5-5")
    )
    reviewer: Annotated[WorkerRoleConfig, LenientMapping] = field(
        default_factory=lambda: WorkerRoleConfig(harness="devin", model="codex")
    )

    def validate(self, config: OrchestratorConfig) -> None:
        """``fallbacks`` is a forbidden key at both rescue use-sites (issue #2118).

        Rejected exactly like an unknown key whenever the key appears at all:
        absent builds the field default ``()``; an explicit ``fallbacks: null``
        is preserved as ``None`` (design P2); anything else is kept as written
        by the class's ``Verbatim`` annotation and lands here unchecked. Field
        keys are relative -- ``run_section_hooks`` adds the ``rescue.`` prefix.
        """
        for name in ("worker", "reviewer"):
            fallbacks = getattr(getattr(self, name), "fallbacks")
            if fallbacks != ():
                raise FieldError(
                    f"{name}.fallbacks",
                    f"absent ({name} takes no fallbacks)",
                    fallbacks,
                    "raw",
                )


@dataclass(frozen=True)
class WatchdogConfig:
    """Stall watchdog for detecting live-PID-but-dead-agent zombies.

    Detects sessions where the PID is alive but the agent loop has died
    (e.g., tool denial in --print mode leaving child processes holding
    the stdout pipe open). The watchdog checks log file mtime and terminal
    error markers to identify stalled sessions.
    """

    enabled: bool = True
    stall_minutes: int = 20
    redispatch_window_minutes: int = 240
    max_auto_redispatch: int = 3
    terminal_error_markers: Annotated[tuple[str, ...], Typed] = (
        "Error: A tool was rejected",
        "Error: Agent error:",
    )
    # Wall-clock deadline (absolute age cap) - applies to both adapters
    wall_clock_minutes: int = 240
    wall_clock_kill: bool = False
    # Loop/no-progress detection (Claude Code only) - window = stall_minutes * multiplier
    loop_stall_multiplier: int = 2
    loop_kill: bool = False
    # Cost/token budget tripwire (issue #163). None/0 = disabled.
    # When enabled, checks cumulative usage from Claude Code's tee'd events.jsonl.
    cost_budget_usd: Annotated[float | None, Typed, BoolTolerant] = None
    token_budget: Annotated[int | None, Typed, BoolTolerant] = None
    # Action when budget is exceeded: "warn" (default, no kill) or "kill"
    cost_budget_action: Annotated[str, Typed, OneOf("warn", "kill")] = "warn"
    # Launch stall detection (issue #221): grace period for shim materialization.
    # Sessions whose log has not grown past the shim marker within this window
    # are classified as launch_stalled and reaped. Default 5 minutes.
    launch_stall_grace_minutes: Annotated[int, Typed, BoolTolerant] = 5
    # Rate-limit deferral (issue #247): when a stalled-looking worker's log tail
    # matches a provider rate-limit signature, defer the stall kill until the
    # parsed reset time plus this slack has elapsed. Default 2 minutes.
    rate_limit_defer_enabled: Annotated[bool, Typed] = True
    rate_limit_defer_slack_minutes: Annotated[int, Typed, BoolTolerant] = 2
    # Inconclusive real-activity probe deferral cap (issue #338). A dead worker
    # whose probe is inconclusive (all sources errored or no match yet) is
    # deferred this many passes before Signal-1 reaps it. Prevents a permanently
    # broken probe from pinning a slot indefinitely while still allowing the
    # downstream liveness checks to avoid false reaps.
    max_inconclusive_probe_deferrals: Annotated[int, Typed, BoolTolerant] = 3
    # Issue #439: a PR whose updatedAt is older than this many minutes and has
    # an empty statusCheckRollup is treated as stuck before review (the worker
    # died before CI could start). It is routed to the rework pipeline with a
    # rebase-onto-main brief. 0 disables the stale-empty-check predicate.
    pre_review_rework_stale_minutes: Annotated[int, Typed, BoolTolerant] = 30
    # Worktree file mtime corroboration (issue #353): a fourth real-activity
    # source that detects progress by scanning files written in the worker's
    # checkout. Workers read/plan for a while before writing, so this source uses
    # its own generous threshold rather than stall_minutes.
    worktree_mtime_enabled: Annotated[bool, Typed] = True
    worktree_mtime_threshold_minutes: Annotated[int, Typed, BoolTolerant] = 45
    worktree_mtime_max_depth: Annotated[int, Typed, BoolTolerant] = 4
    worktree_mtime_exclude_dirs: Annotated[tuple[str, ...], Typed] = (".git", ".venv")
    # Issue #654: time-based escape for a dead dispatched worker whose drift
    # was surfaced by ``_detect_and_handle_orphaned_workers`` but whose PR
    # state did not qualify for auto-reset (clean exit with no push, a non-
    # request_changes decision, a head change without a review callback, ...).
    # Without this, the dispatch label holds indefinitely -- the label only
    # clears when a worker that no longer exists reports back, and there is no
    # time-based escape. After this many minutes since the drift was first
    # surfaced (``orphan_drift_at``), the issue is escalated to
    # ``agent:human-needed`` so a human can inspect the worktree for unpushed
    # commits. 0 disables the time-based escape (reverts to the pre-#654
    # hold-forever behavior). The default (60) matches the "1+ hour" window
    # in the issue title, which is trivially distinguishable from a
    # legitimately long worker session.
    dead_dispatched_reap_minutes: int = 60
    # Issue #1423: upper bound on how many times a ``worktree_foreign_writer``
    # block can be auto-reaped for the same issue before falling back to
    # escalation. Each successful reap resets ``blocked_environment_at`` to
    # ``[]``, so without a separate cross-pass cap a persistently-blocked
    # worktree (a foreign writer that keeps coming back, or a new one
    # appearing each pass) would loop forever between reap and redispatch
    # instead of ever escalating. The counter is a windowed list of reap
    # timestamps (``foreign_writer_reaps`` on the issue entry, same window as
    # ``redispatch_window_minutes``) so it eventually clears once the
    # underlying cause is gone. 0 disables auto-reaping entirely (always
    # escalate at cap exhaustion), consistent with ``max_auto_redispatch``
    # where 0 disables automatic Rework (see RUNBOOK). The default of 2 is the bound
    # the reviewer requested.
    max_foreign_writer_reaps: int = 2
    # Issue #1867: PID-independent finalize for a completed worker handoff.
    # A worker that pushed its branch and wrote ``.worker-outcome.json`` with
    # ``push_succeeded: true`` / ``pr_created: false`` has finished the
    # handoff contract -- the orchestrator is meant to open the PR from the
    # file the moment the session ends, and the file's own contract tells the
    # worker to stop after writing it. While the recorded ``worker_pid`` is
    # still alive, ``_detect_and_handle_orphaned_workers`` treats a fresh,
    # on-target, declared-push outcome as a worker hung on exit and opens the
    # PR from the drafted ``pr_title``/``pr_body`` without waiting for the PID
    # to die. Since FLIP 5 this is a KILL SWITCH, not an age threshold: any
    # value > 0 enables the lane and the magnitude is ignored (the outcome
    # routes immediately, there is no grace window); 0 disables the
    # PID-independent finalize. Without the lane a worker whose process fails
    # to exit leaves the pushed branch and its drafted PR stranded for as long
    # as the PID lingers (the swole #163 incident: PR unopened ~2h).
    worker_outcome_finalize_minutes: Annotated[int, Typed, NonNeg] = 15
    # Issue #2826: the rework brief promises "the orchestrator applies your
    # ``pr_body``/``pr_comment`` for you", but the dead-worker sweep only queued
    # that apply on the completed-outcome route (reviewed head == live head). The
    # head-changed route, the unreviewed ``pr-open`` advance and the drift
    # fall-through never read the outcome, so the edit was dropped with no event
    # and the reviewer kept asking for a body fix no worker could make. True
    # (default) resolves the completed outcome once, ahead of the route fan-out,
    # queues the apply for every with-PR route, holds a head-changed review route
    # until the head is recorded as applied, and rebuilds a verdictless packet
    # that predates an applied body. False restores the routing-conditional
    # behaviour exactly (kill switch).
    apply_rework_outcome_on_every_route: Annotated[bool, Typed] = True


@dataclass(frozen=True)
class WorktreeReclamationConfig:
    """Cadence-gated reclamation of merged-PR worker worktrees from the fleet
    pass (issue #636).

    ``clean_worktrees`` is the junction-safe, merge-gated, liveness-gated sweep
    that ``charlie worktree-clean`` runs on demand. Before this config drove a
    fleet-pass call site, reclamation never fired on the fleet's own cadence --
    worktrees for merged PRs accumulated indefinitely (77 of 81 dead on the
    host this was measured on; ``git worktree list`` became unusable as an
    operator instrument and ``du`` on the worktrees dir timed out).

    ``enabled`` defaults True so the fleet reclaims by default; set False to
    revert to operator-only ``charlie worktree-clean``. ``interval_minutes``
    gates the sweep so the per-candidate ``gh pr view`` cost is proportional to
    elapsed time, not to backlog size or loop frequency -- the sweep makes one
    live REST call per candidate worktree, so running it every pass against an
    80+ backlog would be a per-pass quota spike. The sweep itself is
    idempotent, merge-gated, liveness-gated, and fails closed on an erroring
    ``gh`` (see ``worktree.clean_worktrees``), which are the properties required
    to run it unattended.
    """

    enabled: Annotated[bool, Typed] = True
    interval_minutes: Annotated[int, Typed, AtLeastOne] = 60


@dataclass(frozen=True)
class TestAdequacyConfig:
    """Config for the opt-in test-adequacy gate (janitor.check_test_adequacy).

    ``enabled`` defaults False so an absent config block is a no-op. When enabled,
    ``OrchestratorApp.review()``
    runs the structural check (``janitor.check_test_adequacy``) before packet
    generation: a Tier-1 "pure skip" failure auto-records a ``request_changes``
    decision, and a passing PR gets a test-quality rubric folded into the review
    packet (Tier-2). Tier-3 diff-coverage fields below remain reserved/unread.
    """

    __test__ = False  # Prevent pytest from collecting this as a test class

    enabled: Annotated[bool, Typed] = False
    min_product_lines: Annotated[int, Typed, BoolTolerant] = 10
    # Issue #1707: root- and nested-layout, multi-language defaults live in
    # ``test_adequacy_globs`` (one definition shared with ``CoverageProbeConfig``).
    test_path_globs: Annotated[tuple[str, ...], Typed] = DEFAULT_TEST_PATH_GLOBS
    exempt_path_globs: Annotated[tuple[str, ...], Typed] = (
        "*.md",
        "docs/**",
        "examples/**",
        ".github/workflows/**",
        "*.lock",
        "*.toml",
        "*.cfg",
        "*.ini",
    )
    assertion_markers: Annotated[tuple[str, ...], Typed] = (
        "assert ",
        "pytest.raises",
        "raises(",
        "assert_called",
        "self.assert",
    )
    comment_prefixes: Annotated[tuple[str, ...], Typed] = ("#",)
    require_assertions: Annotated[bool, Typed] = False
    stub_test_seam_keywords: Annotated[tuple[str, ...], Typed] = (
        "route",
        "e2e",
        "byte",
        "call_model",
        "dispatch",
        "lock",
        "concurrent",
    )
    exempt_marker: Annotated[str, Typed, NonEmptyRaw] = "Test-exempt:"
    # Tier 3 (reserved, deferred): diff-coverage extension, not read by any
    # code path yet.
    coverage_enabled: Annotated[bool, Typed] = False
    coverage_command: Annotated[tuple[str, ...], Typed] = ()
    min_diff_coverage: Annotated[float, Typed, BoolTolerant] = 0.0


@dataclass(frozen=True)
class CoverageProbeConfig:
    """Config for the advisory-only static diff-coverage / unwired-symbol
    probes (``diff_coverage_probe.run_static_probe``, issues #1260/#1261).

    ``enabled`` defaults False so an absent config block is a no-op --
    mirrors ``TestAdequacyConfig``. This is a new,
    independent config section: it does NOT read, gate on, or repurpose any
    field of ``TestAdequacyConfig``, including that class's reserved Tier-3
    ``coverage_enabled``/``coverage_command``/``min_diff_coverage`` fields
    above, which describe an unrelated, deferred, subprocess-based
    numeric-coverage design.

    Both probe halves are advisory-only in v1 -- they only add text to the
    review packet and never block dispatch, review, or merge. Promotion to a
    hard gate is explicitly deferred past a 2-week false-positive
    measurement window (see the #1260/#1261 scoping comment); this config
    intentionally has no auto-reject knob.
    """

    enabled: Annotated[bool, Typed] = False

    # -- W3: branch-token-vs-test-add heuristic ------------------------------
    # Path-classification defaults mirror TestAdequacyConfig's own. The
    # *default* is one shared immutable tuple (issue #1707: two hand-kept copies
    # is how a fix to one silently missed the other); each config still
    # overrides its own field independently, so the two gates stay separately
    # configurable.
    test_path_globs: Annotated[tuple[str, ...], Typed] = DEFAULT_TEST_PATH_GLOBS
    exempt_path_globs: Annotated[tuple[str, ...], Typed] = (
        "*.md",
        "docs/**",
        "examples/**",
        ".github/workflows/**",
        "*.lock",
        "*.toml",
        "*.cfg",
        "*.ini",
    )
    comment_prefixes: Annotated[tuple[str, ...], Typed] = ("#",)
    branch_tokens: Annotated[tuple[str, ...], Typed] = (
        "if ",
        "elif ",
        "except ",
        " and ",
        " or ",
        " else ",
    )
    assertion_markers: Annotated[tuple[str, ...], Typed] = (
        "assert ",
        "pytest.raises",
        "raises(",
        "assert_called",
        "self.assert",
    )
    test_function_prefix: Annotated[str, Typed] = "def test_"
    # branch_adds:test_adds ratio above this threshold flags even when
    # test_adds > 0.
    branch_to_assert_ratio_threshold: Annotated[float, Typed, BoolTolerant] = 4.0

    # -- W20 item 1: unwired-symbol AST probe --------------------------------
    check_unwired_symbols: Annotated[bool, Typed] = True
    # Leading-underscore names are excluded -- the probe only flags *public*
    # new symbols.
    private_name_prefix: Annotated[str, Typed] = "_"


@dataclass(frozen=True)
class FleetConfig:
    """Fleet-wide configuration for multi-repo coordination.

    ``global_max_concurrent_sessions`` caps total live worker sessions on this
    host across all registered repos; sessions of a ``remote`` harness (run off
    the host, ``claude-cloud``) are not counted. Default 0 (unlimited) preserves
    current per-repo-only behavior. This addresses worker-count oversubscription only; CPU/RAM
    oversubscription via xdist requires operator discipline (see RUNBOOK.md).

    ``launch_lock_wait_seconds`` (issue #2055) bounds how long a dispatch lane
    retries the fleet launch lock -- jittered retries up to this many seconds
    -- before deferring the pass with ``fleet_lock_held``. It replaced a single
    non-blocking try that cost the loser an entire pass; the lock is now held
    only across governor -> claim -> launch, so a short wait suffices. ``0``
    restores the old single-try behavior. Non-finite values are rejected: an
    infinite budget would hang a lane on a wedged lock, and NaN reaches
    ``time.sleep`` (which raises) inside the retry loop.

    ``max_concurrent_sessions_by_harness`` (issue #2757): per-harness ceilings; see
    :mod:`charlie_work.fleet_harness_caps` for the shape and semantics.

    ``harness_auth_block_enabled`` (issue #2810) is the kill switch for the
    harness-auth fault response (:mod:`charlie_work.harness_auth_block`): a
    worker death whose log shows the harness CLI could not authenticate
    blocks that harness fleet-wide until a probe proves the credential is
    back. ON by default; ``false`` restores the pre-#2810 behaviour exactly
    (no classification, no block, no probe, no alert), and an already-recorded
    block stops being honored the moment it is flipped.

    ``retired`` (issue #2754) is read from the repo's own config file only.
    ``global_config.load_layered_config`` strips it from the fleet-wide
    layer, so a global value cannot retire every repo in the fleet.
    """

    global_max_concurrent_sessions: Annotated[int, Typed, BoolTolerant] = 0
    # #2084 reviewer-lane cap; 0 = disabled. Unlike the worker cap above this key has
    # always rejected a bool and a negative (no BoolTolerant, NonNeg).
    global_max_concurrent_reviews: Annotated[int, Typed, NonNeg] = 0
    launch_lock_wait_seconds: Annotated[float, Typed, NonNeg, Finite] = 10.0
    max_concurrent_sessions_by_harness: Mapping[str, int] = field(default_factory=dict)
    harness_auth_block_enabled: Annotated[bool, Typed] = True
    # Issue #2754: per-repo retirement. The layered loader removes this key
    # from the user-global layer; see repo_retirement.
    retired: Annotated[bool, Typed] = False

    def __post_init__(self) -> None:  # validate + freeze: one point for parsed and hand-built
        key = "max_concurrent_sessions_by_harness"
        object.__setattr__(self, key, freeze_harness_caps(getattr(self, key)))


@dataclass(frozen=True)
class NotifyConfig:
    """Pluggable needs-attention notification sink.

    Detect (supervisor) and escalate (label policy) are separate concerns — this
    section only decides where a digest goes once a needs-attention transition
    has already fired. ``enabled`` defaults False so an absent config block is
    a no-op.
    """

    enabled: bool = False
    sink: str = "file"  # "webhook" | "desktop" | "shell" | "file"
    webhook_url: str = ""
    shell_command: Annotated[tuple[str, ...], CoercedLenient] = ()
    # Empty string means "derive from runtime.state_dir"
    # (layout.notify_digest_default) rather than a fixed literal -- see
    # paths.resolved_layout, the single place that resolves this sentinel.
    file_path: str = ""


# Package worker template for the local-file issue source: commit-only, no
# push, no PR. Becomes ``dispatch.worker_template``'s default when
# ``local_issues.enabled`` (see ``load_config``).
LOCAL_WORKER_TEMPLATE = "worker_local.md"
# Package rework template for the same lane: commits to the existing branch
# instead of pushing to a PR. Becomes ``dispatch.rework_template``'s default
# under ``local_issues.enabled`` (see ``load_config``).
LOCAL_REWORK_TEMPLATE = "rework_local.md"


@dataclass(frozen=True)
class LocalIssuesConfig:
    """Issue source for a repo with no GitHub remote (``local_issues.py``).

    When ``enabled``, issues are markdown files with YAML frontmatter under
    ``issues_dir`` and ``local_issues.github_client_for`` hands the
    orchestrator a file-backed ``GitHubLike`` instead of the ``gh`` client.
    Label names still come from ``LabelConfig`` -- this section only says
    *where* the issues live, not what the workflow states are called.

    ``issues_dir`` is relative to the repo root. It is validated here as a
    relative, non-escaping path; the resolved-path containment check (the one
    a junction cannot fool) runs where the path is first used, in
    ``LocalFileGitHub.__post_init__``.

    ``commit_writes`` (issue #2434): the backend's tracker writes are committed
    at the end of every loop pass (``orchestration.local_tracker_flush``, one
    batched ``chore(issues): <verb> #<n>`` commit per issue), so the consumer
    repo's tracked issue files never stay dirty and the tracker's source of
    truth lives in git history, not only the working tree. ``false`` is the
    kill switch: writes accumulate uncommitted exactly as before, and the
    doctor's tracker-writes check turns into a note instead of escalating.
    """

    enabled: Annotated[bool, Typed] = False
    issues_dir: Annotated[str, Typed, NonEmpty, RelativePath] = "docs/issues"
    commit_writes: Annotated[bool, Typed] = True


@dataclass(frozen=True)
class LocalLaneConfig:
    """Knobs for the local (no-remote) review/merge lane (``local_lanes.py``).

    ``kill_switch_stall_hours``: on a ``local_issues`` repo an explicit
    ``review_dispatch.enabled: false`` or ``auto_merge.enabled: false`` is a
    deliberate kill switch and stays honored -- but it dead-ends every
    finished ticket at ``agent:review-ready`` with no signal (issue #1968).
    While a disabled switch coexists with a review-ready issue older than
    this many hours, the lane emits a ``local_lane_kill_switch_stalled``
    warning event each pass (surfaced by ``charlie doctor``'s matching check
    and the heartbeat's ``local_lane_kill_switch_stalled`` anomaly). ``0``
    mutes the alarm only -- the kill switches themselves are unaffected.
    """

    kill_switch_stall_hours: Annotated[float, Typed, NonNeg] = 12.0


@dataclass(frozen=True)
class RunnersConfig:
    """GitHub Actions runner management.

    ``cancel_superseded_main_runs`` defaults False so an absent config block is
    a no-op. When enabled, cancels queued runs on the default branch for the
    configured workflow, keeping only the newest (its tree contains every
    earlier merge).

    ``fleet_autoscale_prologue`` defaults False so an absent config block is
    a no-op. When enabled, runs the autoscale decision before fleet bash-rats.
    """

    enabled: Annotated[bool, Typed] = False
    cancel_superseded_main_runs: Annotated[bool, Typed] = False
    default_branch: Annotated[str, Typed] = "main"
    workflow_name: Annotated[str, Typed] = ""
    fleet_autoscale_prologue: bool = False


@dataclass(frozen=True)
class MainCiReclaimConfig:
    """Per-pass reclaim of superseded, not-yet-started ``main`` CI runs (#863, #815).

    Distinct from ``RunnersConfig.cancel_superseded_main_runs`` above: that
    mechanism only fires inside this orchestrator's own successful-merge
    codepath, has no strict-ancestor check, and keeps only the single
    newest-by-``createdAt`` queued run. This section instead wires
    ``main_ci_reclaim.reclaim_superseded_main_ci_runs`` into every fleet
    loop pass regardless of merge source (Aviator, a direct ``gh pr merge``,
    or this orchestrator's own merge) -- see that module's docstring for the
    full rationale and safety invariant.

    ``enabled`` defaults True for the same reason as ``ReconcilePassConfig``:
    the repair direction is provably safe (only strict ancestors of main's
    current tip, verified via local git, and only not-yet-started runs,
    re-checked immediately before cancellation), so it is safe to run
    unattended on every pass. The knob exists for rollback, not opt-in.
    """

    enabled: Annotated[bool, Typed] = True
    workflow_filename: Annotated[str, Typed] = "ci.yml"


@dataclass(frozen=True)
class SupervisorConfig:
    """Configuration for the supervised infill loop (``charlie bash-rats`` default mode).

    ``poll_interval_seconds``: how often to check for local-signal deltas when
    no pass is warranted (default 20 s).
    ``full_pass_interval_seconds``: fallback — run a pass even without a local
    delta to catch GitHub-side changes (default 300 s / 5 min).
    ``active_cooldown_seconds``: sleep after a pass that dispatched or merged
    something (default 30 s — stagger starts, respect rate limits).
    ``max_runtime_minutes``: hard wall-clock cap; 0 = unlimited (default).

    Issue #1978: the knobs only the cross-repo fleet supervisor daemon reads
    (``max_pass_runtime_seconds``, ``self_deploy_failure_alarm``,
    ``self_deploy_pull_ci_fleet``, ``zero_pass_alarm``,
    ``wedge_kill_loop_alarm``, ``dependency_sync_starvation_seconds``,
    ``fleet_lane_concurrency``, ``reap_sweep_interval_seconds``) moved to
    ``FleetSupervisorConfig`` under the ``fleet_supervisor:`` section. The
    four fields below are the ones both loops share -- ``run_supervised``
    (per-repo) and ``run_fleet_supervise`` (fleet) each poll, cool down, and
    bound their own runtime on the same cadence knobs. Issue #1979 removed
    the migration window's legacy fallback: a moved key still written under
    ``supervisor:`` now fails validation as an ordinary unknown key.
    """

    poll_interval_seconds: Annotated[int, Typed, BoolTolerant] = 20
    full_pass_interval_seconds: Annotated[int, Typed, BoolTolerant] = 300
    active_cooldown_seconds: Annotated[int, Typed, BoolTolerant] = 30
    max_runtime_minutes: Annotated[int, Typed, BoolTolerant] = 0


@dataclass(frozen=True)
class SignatureRule:
    """One config-extensible pattern -> failure_kind mapping.

    ``pattern`` is a regex (re.IGNORECASE, re.search semantics) matched
    against extracted post-mortem tool-call content. Operators can add
    project-specific block-hook signatures without a code change — see
    PostMortemConfig.signature_rules.
    """

    pattern: Annotated[str, Typed, NonEmptyRaw, Regex]
    kind: Annotated[str, Typed, NonEmptyRaw]


@dataclass(frozen=True)
class PostMortemConfig:
    """Devin sessions.db post-mortem extraction (issue #261, extends #260).

    After a worker is reaped as dead, this reads the last N ``message_nodes``
    from the Devin CLI's local session store (sessions.db) to recover the
    terminal tool call — most importantly a ``decision:block`` (a worker
    killed by a push-gate hook mid-work, not a stall/crash/quota exhaustion).
    That distinction matters operationally: a blocked worker's local commits
    are real and worth preserving (see attempt_refs.py), and hot-redispatching
    it into the same hook immediately is pointless — it escalates instead.

    ``enabled`` defaults True (unlike the other opt-in sections) because
    post-mortem extraction is read-only, best-effort, and degrades to a
    silent no-op on any DB problem (missing file, lock, schema drift) —
    there is no behavior to opt out of that isn't already a no-op on failure.

    ``signature_rules`` classifies extracted message-node content into a
    ``failure_kind``; only the ``worker_blocked`` kind currently changes
    reaper behavior (suppresses hot redispatch, escalates instead), but the
    list is config-extensible so new terminal-tool signatures can be added
    without a code change.

    These same rules also drive ``post_mortem.classify_and_record``'s
    log-tail fallback (issue #260, corrected premise): when sessions.db
    extraction is disabled, unavailable (locked/missing/schema-drifted), or
    matched but found no ``worker_blocked`` signature among the message
    nodes, the worker's own log tail is the only remaining signal. Rather
    than add a parallel config surface for that fallback, it reuses this
    same ``signature_rules`` list (filtered to ``kind == "worker_blocked"``)
    so a new block-hook signature is one config edit, not two. The
    ``"A tool was rejected by the user"`` rule below is that fallback's
    primary target — it is the exact phrasing the Devin CLI prints to its
    own log/stdout when a PreToolUse hook blocks a tool call, distinct from
    the ``"Tool blocked:"`` prefix that appears in sessions.db message-node
    content.
    """

    enabled: Annotated[bool, Typed] = True
    # "" resolves to %APPDATA%\devin\cli\sessions.db at read time (env-expanded,
    # never hardcoded — see post_mortem._default_db_path).
    db_path: Annotated[str, Typed] = ""
    # How many of the most recent message_nodes to pull per matched session.
    message_node_limit: Annotated[int, Typed, BoolTolerant] = 10
    # Slack applied to both ends of the [started_at, reaped_at] window when
    # matching a session by working_directory (clock skew / write-lag tolerance).
    match_window_margin_seconds: Annotated[int, Typed, BoolTolerant] = 120
    # When worker.started_at itself fails to parse, the match window can no
    # longer be anchored to it — falling back to a narrow now-minus-margin
    # window (the old behavior) missed real sessions that started well
    # before "now" (the reap can run long after the worker actually died).
    # Widen to this lookback from "now" instead; recorded on the resulting
    # PostMortemRecord as window_start_fallback so a false non-match is
    # diagnosable. Default 6h comfortably covers any single dispatch.
    unparseable_started_at_lookback_seconds: Annotated[int, Typed, BoolTolerant] = 21600
    signature_rules: tuple[SignatureRule, ...] = (
        SignatureRule(pattern=r"Tool blocked:", kind="worker_blocked"),
        SignatureRule(pattern=r"decision\s*:\s*block", kind="worker_blocked"),
        SignatureRule(pattern=r"A tool was rejected by the user", kind="worker_blocked"),
    )
    # Issue #1234: refuse the locked-DB temp-copy fallback when sessions.db
    # exceeds this size. A best-effort diagnostic must never write a multi-GB
    # copy to temp — with a 12 GB sessions.db each fallback invocation costs
    # 12 GB, and imperfect cleanup turns that into a permanent disk-filler.
    # Default 256 MB; the read-only URI path is unaffected (no copy made).
    temp_copy_max_bytes: int = 256 * 1024 * 1024
    # Issue #1234: stale ``charlie-work-postmortem-*`` temp dirs older than
    # this are reclaimed at the start of every fallback invocation, so a leak
    # from a pass killed mid-copy (supervisor self-deploy restart cycle) is
    # transient rather than permanent. Default 2 hours — comfortably longer
    # than any single post-mortem pass (minutes) yet short enough that leaks
    # cannot accumulate across a day.
    temp_copy_reclaim_max_age_hours: int = 2


@dataclass(frozen=True)
class HeartbeatConfig:
    """Knobs for the fleet heartbeat script (``scripts/heartbeat_check.py``).

    The heartbeat is a read-only, stdlib-only script that runs outside the
    orchestrator on a fleet cadence; it reads this section from the raw YAML
    mapping (``load_orchestrator_config`` in ``heartbeat_worktree.py``), so
    every field here must also be reachable -- with the same default -- by a
    reader that cannot import this module. The mirror of
    ``stale_mention_parked_labels`` lives at
    ``scripts/heartbeat_stale_mentions.STALE_MENTION_PARKED_LABELS_DEFAULT``
    and a drift-guard test asserts the two stay equal.
    """

    # Issue #2048: the ``stale-open-issue-mentions`` check ignores a merged-work
    # mention of an open issue when the issue carries a parked label -- a human
    # has already dispositioned it, so the mention is not closure evidence
    # anyone needs to act on. The default is the fleet's shared non-lifecycle
    # triage taxonomy (the same set ``heartbeat_check``'s armable-pool gate
    # mirrors as ``ARMABLE_GATING_LABELS``) plus the conventional tracker/
    # umbrella/epic names the issue enumerates. Active labels (``agent:*`` and
    # the configured ``labels:`` lifecycle values) are excluded separately.
    stale_mention_parked_labels: Annotated[tuple[str, ...], NotNull] = (
        "blocked",
        "needs-design",
        "human-action",
        "question",
        "wontfix",
        "duplicate",
        "invalid",
        "tracker",
        "umbrella",
        "epic",
    )

    def __post_init__(self) -> None:
        # Same coercion contract as DispatchConfig.human_merge_labels: a bare
        # string wraps rather than iterates, and a list becomes a tuple so the
        # frozen instance stays hashable on every construction path.
        value = self.stale_mention_parked_labels
        if isinstance(value, str):
            normalized = (value,)
        elif isinstance(value, (list, tuple)):
            normalized = tuple(str(v) for v in value)
        else:
            raise FieldError(
                "stale_mention_parked_labels", "list of label names or a string", value, "type"
            )
        object.__setattr__(self, "stale_mention_parked_labels", normalized)


def _runner_floors_agree(allocation: RunnerAllocationConfig, config: OrchestratorConfig) -> None:
    """Cross-section floor check (issue #600).

    ``runner_scaling`` and ``runner_allocation`` both declare a "minimum runners per repo"
    floor on different axes -- scaling keeps runners *registered* (provisioning/
    deregistering), allocation keeps listeners *running* (starting/stopping
    already-configured listeners). When both are enabled, an allocation floor higher than
    the scaling floor is unsatisfiable: allocation caps each repo's target at its
    registered runner count (``runner_allocation.plan_allocation``), so
    ``min_running_per_repo > min_runners`` silently degrades to ``min_runners`` with
    nothing reconciling the two. Reject it at load time rather than documenting the
    caveat. The reverse (``min_runners > min_running_per_repo``) is a legitimate buffer --
    registered but parked runners that allocation promotes on demand -- and is allowed.
    """
    scaling = config.runner_scaling
    if (
        scaling.enabled
        and allocation.enabled
        and allocation.min_running_per_repo > scaling.min_runners
    ):
        raise FieldError(
            "min_running_per_repo",
            "<= runner_scaling.min_runners when both sections are enabled (floors disagree; "
            "allocation cannot keep more listeners running than scaling provisions)",
            f"{allocation.min_running_per_repo} > {scaling.min_runners}",
            "raw",
        )


@dataclass(frozen=True)
class OrchestratorConfig:
    labels: LabelConfig = field(default_factory=LabelConfig)
    dispatch: DispatchConfig = field(default_factory=DispatchConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    review_dispatch: ReviewDispatchConfig = field(default_factory=ReviewDispatchConfig)
    quota_probe: QuotaProbeConfig = field(default_factory=QuotaProbeConfig)
    reconcile_pass: ReconcilePassConfig = field(default_factory=ReconcilePassConfig)
    deescalation: DeescalationConfig = field(default_factory=DeescalationConfig)
    auto_merge: AutoMergeConfig = field(default_factory=AutoMergeConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    devin: DevinConfig = field(default_factory=DevinConfig)
    claude_code: ClaudeCodeConfig = field(default_factory=ClaudeCodeConfig)
    api_worker: ApiWorkerConfig = field(default_factory=ApiWorkerConfig)
    opencode: OpenCodeConfig = field(default_factory=OpenCodeConfig)
    cloud: CloudConfig = field(default_factory=CloudConfig)
    main_sync: MainSyncConfig = field(default_factory=MainSyncConfig)
    rescue: RescueConfig = field(default_factory=RescueConfig)
    worker: Annotated[
        WorkerRoleConfig,
        # Harness membership is enforced at the top-level worker only, not on
        # ``WorkerRoleConfig`` itself: the class is reused for rescue.worker/.reviewer,
        # and rescue.reviewer's documented default harness ("devin") is not a member of
        # ``harnesses.WORKER_HARNESSES``.
        FieldRules(
            harness=(Typed, NotNull, OneOf(*sorted(WORKER_HARNESSES))),
            fallbacks=(NullIsDefault, role_entries(WORKER_HARNESSES, allow_effort=False)),
        ),
        Check(check_role_chain),
    ] = field(default_factory=WorkerRoleConfig)
    reviewer: Annotated[ReviewerRoleConfig, Check(check_reviewer_role_chain)] = field(
        default_factory=ReviewerRoleConfig
    )
    watchdog: WatchdogConfig = field(default_factory=WatchdogConfig)
    worktree_reclamation: WorktreeReclamationConfig = field(
        default_factory=WorktreeReclamationConfig
    )
    test_adequacy: TestAdequacyConfig = field(default_factory=TestAdequacyConfig)
    coverage_probe: CoverageProbeConfig = field(default_factory=CoverageProbeConfig)
    fleet: FleetConfig = field(default_factory=FleetConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    local_issues: LocalIssuesConfig = field(default_factory=LocalIssuesConfig)
    local_lane: LocalLaneConfig = field(default_factory=LocalLaneConfig)
    runners: RunnersConfig = field(default_factory=RunnersConfig)
    main_ci_reclaim: MainCiReclaimConfig = field(default_factory=MainCiReclaimConfig)
    # ``RunnerScalingConfig``/``RunnerAllocationConfig`` are ci_fleet-owned and cannot carry
    # markers themselves (ADR-0002, ``tests/test_ci_fleet_seams.py``), so this repo's
    # declaration of the section -- the field -- carries the rules. ``BoolTolerant`` is the
    # legacy ``isinstance(v, int)`` behaviour (a YAML ``true`` passed as an int knob).
    runner_scaling: Annotated[
        RunnerScalingConfig,
        FieldRules(
            enabled=Typed,
            managed_root=Typed,
            runner_dir_prefix=Typed,
            runner_name_template=Typed,
            package_zip=Typed,
            min_runners=(Typed, BoolTolerant),
            max_runners=(Typed, BoolTolerant),
            idle_scale_down_minutes=(Typed, BoolTolerant),
            cooldown_minutes=(Typed, BoolTolerant),
            ram_per_job_gb=(Typed, BoolTolerant),
            min_free_ram_gb=(Typed, BoolTolerant),
            max_host_cpu_pct=(Typed, BoolTolerant),
        ),
    ] = field(default_factory=RunnerScalingConfig)
    # Host-wide (#600, #763): one physical machine, so a per-repo layer must not hold its
    # own opinion. ``ci_fleet``'s own ``__post_init__`` owns the remaining rules
    # (per-repo ceilings, affinity). Since issue #2116 the validator's class-level
    # null rule defaults a scalar ``key: null`` back to the field's declared default
    # before the constructed value reaches those comparisons (it used to surface as a
    # ``ConstructionError`` the #665 rescue re-raised); a non-scalar ``null`` (e.g.
    # ``max_running_per_repo``) still raises -- construction errors stay loud, and a
    # use-site ``NotNull`` on this section would make the failure a rescuable
    # ``FieldError`` silently discarding the global layer (cfg review R2-B1).
    # ``deferred_demand`` is the deliberate exception: its use-site ``Entries`` rule makes a
    # bad ``after_seconds`` (non-int, <= 0) a rescuable ``FieldError``, so with a per-repo
    # config present the #665 rescue discards the global layer (the warning names the key)
    # and ``deferred_demand`` falls back to ``()`` -- the same outcome as the bounded
    # scalars above (``NonNeg``). A bad ``labels`` has no use-site rule, so ``ci_fleet``'s
    # ``DeferredDemand.__post_init__`` rejects it as a loud ``ConstructionError``. Both
    # outcomes are pinned in tests/test_runner_allocation_deferred_demand.py.
    runner_allocation: Annotated[
        RunnerAllocationConfig,
        HostWideOnly,
        FieldRules(
            enabled=Typed,
            managed_root=Typed,
            max_running_runners=(Typed, NonNeg),
            min_running_per_repo=(Typed, NonNeg),
            demand_idle_samples=(Typed, NonNeg),
            max_runs_scanned=(Typed, NonNeg),
            # ci-fleet host I/O and leak-drain knobs: bools and paths, no coercion.
            host_io=Typed,
            host_io_manifest=Typed,
            leak_drain=Typed,
            leak_probe_path=Typed,
            host_io_auto_exclusions=Typed,
            deferred_demand=Entries(after_seconds=(Typed, Positive)),
        ),
        Check(_runner_floors_agree),
    ] = field(default_factory=RunnerAllocationConfig)
    runner_capacity_escalation: Annotated[RunnerCapacityEscalationConfig, HostWideOnly] = field(
        default_factory=RunnerCapacityEscalationConfig
    )
    supervisor: SupervisorConfig = field(default_factory=SupervisorConfig)
    fleet_supervisor: Annotated[FleetSupervisorConfig, HostWideOnly] = field(
        default_factory=FleetSupervisorConfig
    )
    # One machine, one slot pool (issue #2124): host-wide like the runner sections.
    test_slots: Annotated[SlotPoolConfig, HostWideOnly] = field(default_factory=SlotPoolConfig)
    # One dashboard per machine (ADR-0008): host-wide like the fleet supervisor.
    dashboard: Annotated[DashboardConfig, HostWideOnly] = field(default_factory=DashboardConfig)
    # The foreman layer (ADR-0010): foremen live under fleet_dir()/foremen/,
    # so its settings are fleet-wide — host-wide like the sections above.
    foreman: Annotated[ForemanConfig, HostWideOnly, Check(check_role_chain)] = field(
        default_factory=ForemanConfig
    )
    post_mortem: PostMortemConfig = field(default_factory=PostMortemConfig)
    heartbeat: HeartbeatConfig = field(default_factory=HeartbeatConfig)

    # Provenance, not values (issue #943). Paths of the config files that were
    # actually read to produce this value, in merge order (global layer first,
    # per-repo last). An empty tuple means *nothing was read* and every section
    # below is a dataclass default.
    #
    # Why this belongs on the value rather than only in a log line: a resolved
    # config records what a section *became*, never whether the file that
    # declares it was read, so `load_config()` with no path returns something
    # indistinguishable from a fully-configured fleet whose features happen to
    # be switched off. That ambiguity is the #590 diagnosis cost and it is what
    # `global_config.load_layered_config` already logs about but could not
    # hand to a caller.
    #
    # ``metadata={"provenance": True}`` is load-bearing: `load_config` derives
    # the set of valid YAML section names from `fields(OrchestratorConfig)`, so
    # without the marker a config file could declare `sources:` and assert its
    # own provenance -- a field whose entire purpose is to be trustworthy would
    # become the one field an untrusted input can forge. The marker is read
    # there rather than a hard-coded name so a second provenance field cannot
    # be added without inheriting the exclusion.
    #
    # ``compare=False`` because provenance is metadata about how a value was
    # obtained, not part of the value: two configs with identical sections are
    # the same config whether they came from one file, two, or none.
    sources: tuple[str, ...] = field(default=(), compare=False, metadata={"provenance": True})


def default_config_path(repo_root: Path) -> Path:
    """The default per-repo config candidate: ``repo_root / orchestrator.config.yaml``.

    Single source for the candidate path so ``find_config_path`` (existence-gated
    resolution for the loader) and ``config_layer_paths`` (slot enumeration for
    the fleet retirement sweep, issue #1976) cannot drift apart on the filename.
    """
    return repo_root / DEFAULT_CONFIG_FILENAME


def find_config_path(repo_root: Path, explicit: Path | None = None) -> Path | None:
    """Resolve the config file: an explicit path wins; otherwise the consumer
    repo's root-level ``orchestrator.config.yaml`` if present; otherwise None
    (pure dataclass defaults)."""
    if explicit is not None:
        return explicit
    candidate = default_config_path(repo_root)
    return candidate if candidate.exists() else None


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    return value if isinstance(value, dict) else {}


# Keys retired from a section that live configs may still carry: dropped before
# validation so they are silently ignored rather than rejected as unknown (a rejection
# would brick a self-deploy onto a config written before the retirement).
_RETIRED_KEYS: Mapping[str, frozenset[str]] = MappingProxyType(
    {"labels": frozenset({"blocked"})}  # issue #1963
)


def _scoped_raw(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    """The part of a raw section that is validated: retired keys and, for the
    deliberately scoped ``deescalation`` section (#1314), un-annotated keys removed."""
    retired = _RETIRED_KEYS.get(name, frozenset())
    kept = {k: v for k, v in raw.items() if k not in retired}
    if name == "deescalation":
        return project_scoped_keys(DeescalationConfig, kept)
    return kept


def known_config_sections() -> frozenset[str]:
    """The section names ``load_config`` accepts at the top level.

    Derived from ``OrchestratorConfig``'s dataclass fields rather than a
    hand-maintained list, so a new section is automatically valid the moment
    its field is added. Provenance fields (see ``OrchestratorConfig.sources``)
    are excluded -- a config file must never be able to declare where it came
    from -- and that exclusion is keyed off field metadata rather than a name
    so it cannot be forgotten for a future provenance field.

    Shared with :func:`charlie_work.global_config.load_layered_config`, which
    needs the same set to reject an unknown *section name* before its
    merge drops an empty-bodied one -- see issue #962.
    """
    return frozenset(
        f.name for f in fields(OrchestratorConfig) if not f.metadata.get("provenance")
    )


def build_config_from_data(data: dict[str, Any]) -> OrchestratorConfig:
    """Validate an in-memory raw-YAML dict and build the ``OrchestratorConfig``.

    This is the shared validation core behind both config entry points:
    ``load_config`` reads a single file into a dict and calls this, and
    ``global_config.load_layered_config`` calls this directly on its merged
    dict -- no intermediate file, so the layered merge never touches disk
    (issue #704).

    ``sources`` is deliberately left at its dataclass default (``()``): a
    bare dict carries no path, so provenance is the caller's job. Both
    callers apply their own ``sources`` via ``dataclasses.replace`` on the
    value this returns.
    """
    # Section-processing below mutates the per-section sub-dicts in place
    # (e.g. coercing a YAML list to a tuple) -- that was always harmless when
    # this logic lived inline in ``load_config``, because its ``data`` was a
    # freshly-parsed dict nobody else held a reference to. Now that a caller
    # (``load_layered_config``) can hand in a dict it built and does not
    # discard, mutating it in place would be a new, surprising side effect on
    # the caller's object -- exactly what CLAUDE.md's immutability rule
    # forbids. A deep copy keeps this function's contract "reads a dict, does
    # not touch it" regardless of what future callers do with their copy.
    data = copy.deepcopy(data)
    known_sections = known_config_sections()
    unknown = sorted(set(data) - known_sections)
    if unknown:
        raise unknown_sections_error(unknown, known_sections)
    by_name = {spec.name: spec for spec in field_specs(OrchestratorConfig)}
    built: dict[str, Any] = {}
    for f in fields(OrchestratorConfig):
        if f.metadata.get("provenance"):
            continue
        raw = _section(data, f.name)
        built[f.name] = validate_section(
            by_name[f.name].item,
            _scoped_raw(f.name, raw),
            path=f.name,
            rules=field_rules(OrchestratorConfig, f.name),
        )
    local_issues = built["local_issues"]
    # A repo with no remote cannot satisfy the default worker prompt, which
    # mandates push + PR and calls anything less a task failure. Re-default
    # the template HERE, once, so ``dispatch.worker_template`` stays the single
    # source of truth every consumer already reads (the prompt writer, the
    # #713 startup drift check, ``doctor``, the template digest) -- none of
    # them needs to know a local backend exists. An explicit operator value
    # wins: only the *default* moves.
    if local_issues.enabled and "worker_template" not in _section(data, "dispatch"):
        built["dispatch"] = replace(built["dispatch"], worker_template=LOCAL_WORKER_TEMPLATE)
    if local_issues.enabled and "rework_template" not in _section(data, "dispatch"):
        built["dispatch"] = replace(built["dispatch"], rework_template=LOCAL_REWORK_TEMPLATE)
    # Issue #1844: a no-remote repo has no GitHub review lane to defer to, so
    # the automated local review lane IS the review -- default it on, the same
    # way the worker/rework templates re-default above. An explicit
    # ``review_dispatch.enabled`` (either value) wins: only the default moves.
    if local_issues.enabled and "enabled" not in _section(data, "review_dispatch"):
        built["review_dispatch"] = replace(built["review_dispatch"], enabled=True)
    # ``sources`` is left at its dataclass default here -- this function
    # only ever sees a dict, never a path. ``load_config`` below (and
    # ``load_layered_config``) are the ones that know what path(s) the
    # data came from, and they attach that provenance with ``replace``.
    config = OrchestratorConfig(**built)
    run_section_hooks(config)
    return config


def load_config(path: Path | None = None) -> OrchestratorConfig:
    # One binding for both the read and the provenance it produces. Deriving
    # ``sources`` from a *second* ``path.exists()`` call would let the two
    # disagree if the file is created or removed between them, which is exactly
    # the class of lie this field exists to prevent.
    source_path = path if path is not None and path.exists() else None
    raw = (
        yaml.safe_load(source_path.read_text(encoding="utf-8")) if source_path is not None else {}
    )
    data = raw if isinstance(raw, dict) else {}
    config = replace(
        build_config_from_data(data),
        # ``path`` as given, not ``resolve()``d: this is the string the caller
        # passed and the one the layered-config log lines print, so the two are
        # directly comparable, and resolve() can raise on paths exists() already
        # tolerated.
        sources=(str(source_path),) if source_path is not None else (),
    )
    # Issue #1976: a registered deprecated key in the file just read is worth
    # an event, attributed to this file. Emitted after the build so the
    # event's state path can honour the loaded ``runtime.state_dir``; a file
    # that fails validation never gets this far, and the retirement sweep
    # re-reads the raw file anyway.
    if source_path is not None:
        try:
            emit_deprecated_key_reads(
                data,
                source_path=source_path,
                state_path=repo_state_path(source_path.parent, config.runtime.state_dir),
            )
        except Exception:  # noqa: BLE001 — deprecation telemetry must never break config load
            logger.debug("config_key_deprecated_read emit failed for %s", source_path)
    return config
