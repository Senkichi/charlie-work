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
from ci_fleet.config import (  # noqa: F401  (deliberate re-export)
    RunnerAllocationConfig,
    RunnerScalingConfig,
)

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

from .capacity_starvation_escalation import (  # noqa: F401  (deliberate re-export)
    RunnerCapacityEscalationConfig,
)

from .github_capabilities.circuit_breaker import (  # noqa: F401  (deliberate re-export)
    GhCircuitBreakerConfig,
)

from .deescalation_config import project_scoped_keys

from .config_deprecations import emit_deprecated_key_reads, repo_state_path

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

CLAUDE_CODE_PROMPT_FILENAME = ".orchestrator-prompt.md"

WRITER_MARKER_FILENAME = ".charlie-writer.json"

WORKER_OUTCOME_FILENAME = ".worker-outcome.json"

LAUNCHER_OWNED_DIRS: tuple[str, ...] = (".devin", ".git_worktree_dir")


def _normalize_injected_paths(paths: tuple[str, ...] | list[str]) -> tuple[str, ...]:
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
DETERMINISTIC_JUDGMENT_ESCALATION_FAILURE_KINDS: frozenset[str] = frozenset(
    {"worktree_unsafe_local_commits", "worktree_unsafe_uncommitted_work"}
)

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
    priority_prefix: str = "priority:"
    operator_queue: str = "agent:operator-queue"
    collect_gate_exempt: str = "collect-gate-exempt"
    review_ready: str = "agent:review-ready"
    cross_repo_override: str = "agent:cross-repo-override"
    model_tier_prefix: str = "model:"
    host_prefix: str = "host:"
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
    human_merge_labels: Annotated[tuple[str, ...], Typed, NotNull] = ()
    operator_gated_checks: Annotated[tuple[str, ...], Typed, NotNull] = ()
    host: Annotated[str | None, Typed, NonEmpty] = None
    default_host: Annotated[bool, Typed, NotNull] = True
    worker_template: str = "worker.md"
    rework_template: str = "rework.md"
    test_command: Annotated[str, Typed, NullIsDefault] = ""
    worker_selection_probe: Annotated[bool, Typed, NullIsDefault] = True
    max_concurrent_sessions: int = 0
    max_open_agent_prs: Annotated[int, Typed, NonNeg] = 0
    ci_capacity_headroom_ratio: Annotated[float, Typed, NonNeg] = 0.0
    host_load_max_pytest_processes: Annotated[int, Typed, NonNeg] = field(
        default_factory=lambda: (os.cpu_count() or 0) * 3
    )
    host_load_max_pytest_trees: Annotated[int, Typed, NonNeg] = field(
        default_factory=lambda: (os.cpu_count() or 0) // 2
    )
    materialize_dirs: Annotated[tuple[str, ...], Coerced] = ()
    base_ref: Annotated[str, Typed] = ""
    order: Annotated[str, Typed, OneOf("oldest", "newest")] = "oldest"
    launch_stagger_seconds: Annotated[int, Typed, BoolTolerant, NonNeg] = 45
    finalize_limit: Annotated[int, Typed, BoolTolerant, NonNeg] = 25
    injected_paths: Annotated[tuple[str, ...], Typed] = ()
    worker_prompt_comment_associations: Annotated[tuple[str, ...], Typed, NotNull] = (
        DEFAULT_COMMENT_ASSOCIATIONS
    )
    worker_prompt_excluded_comment_authors: Annotated[tuple[str, ...], Typed, NotNull] = ()
    worker_prompt_max_comments: Annotated[int, Typed, NonNeg] = 20
    worker_prompt_max_comment_chars: Annotated[int, Typed, NonNeg] = 12000
    dispatch_staleness_minutes: Annotated[int, Typed, NonNeg] = 240
    dependency_stall_minutes: Annotated[int, Typed, NonNeg] = 1440
    archive_unreachable_local_commits: Annotated[bool, Typed] = True
    resume_throttled_attempts: Annotated[bool, Typed] = True
    salvage_push_retries: Annotated[int, Typed, NonNeg] = 3

    def __post_init__(self) -> None:
        if self.injected_paths:
            base = list(self.injected_paths)
        else:
            base = [CLAUDE_CODE_PROMPT_FILENAME]
        for protocol_file in (WRITER_MARKER_FILENAME, WORKER_OUTCOME_FILENAME):
            if protocol_file not in base:
                base.append(protocol_file)
        object.__setattr__(self, "injected_paths", _normalize_injected_paths(base))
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
    max_rework_cycles: int = 2
    require_tests_or_rationale: bool = True
    require_issue_link: bool = True
    max_conflict_rework_attempts: int = 2
    max_no_op_rework_attempts: int = 2
    rework_stall_minutes: int = 240
    post_verdict_comment: bool = True
    stale_checks_grace_minutes: Annotated[int, Typed, NonNeg] = 15
    stale_checks_max_retriggers: Annotated[int, Typed, NonNeg] = 3
    foreign_issue_ref_confirm_passes: Annotated[int, Typed, AtLeastOne] = 2
    foreign_issue_ref_reprobe_hours: Annotated[int, Typed, NonNeg] = 24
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
    require_fleet_ownership: bool = True

    def __post_init__(self) -> None:
        value = self.human_decision_markers
        normalized = (str(value),) if isinstance(value, str) else tuple(str(v) for v in value)
        object.__setattr__(self, "human_decision_markers", normalized)


@dataclass(frozen=True)
class QuotaProbeConfig:
    enabled: Annotated[bool, Typed] = True
    interval_minutes: Annotated[int, Typed, AtLeastOne] = 15
    model: Annotated[str, Typed, NonEmpty] = "claude-haiku-4-5"
    timeout_seconds: Annotated[int, Typed, AtLeastOne] = 60
    prompt: Annotated[str, Typed, NonEmpty] = "Reply with the single word OK and nothing else."


@dataclass(frozen=True)
class ReconcilePassConfig:
    enabled: Annotated[bool, Typed] = True
    interval_minutes: Annotated[int, Typed, AtLeastOne] = 30
    terminal_state_alert_days: Annotated[int, Typed, AtLeastOne] = 2


@dataclass(frozen=True)
class DeescalationConfig:
    enabled: bool = True
    interval_minutes: int = 30
    max_auto_deescalations: int = 2
    identical_reason_recurrence_window_minutes: Annotated[int, Typed, NonNeg, NullIsDefault] = 1440
    operator_queue_review_interval_minutes: Annotated[int, Typed, NonNeg, NullIsDefault] = 0
    operator_queue_depth_threshold: Annotated[
        int,
        Typed,
        NonNeg,
        NullIsDefault,
        Note("blocked-ready-issue count, not root-issue count -- see issue #1768"),
    ] = 5
    parked_root_stall_threshold_hours: Annotated[float, Typed, NonNeg, NullIsDefault] = 24.0
    parked_root_stall_reminder_hours: Annotated[float, Typed, NonNeg, NullIsDefault] = 24.0


@dataclass(frozen=True)
class ReviewDispatchConfig:
    enabled: Annotated[bool, Typed] = False
    reviews_dir: Annotated[str, Typed] = ""
    max_local_review_processes: Annotated[int, Typed, BoolTolerant, NonNeg] = 2
    max_concurrent_reviews: int = 3
    quota_probe_interval_minutes: int = 15
    quota_probe_max_interval_minutes: Annotated[int, Typed, NonNeg] = 240
    quota_reset_hours: int = 5
    max_review_dispatch_attempts: Annotated[int, Typed, AtLeastOne] = 3
    max_consecutive_review_log_unreadable: Annotated[int, Typed, NonNeg] = 3
    max_consecutive_review_api_errors: Annotated[int, Typed, NonNeg] = 3
    review_max_turns: Annotated[int, Typed, NonNeg] = 40
    incremental_review: Annotated[bool, Typed] = True
    incremental_review_max_turns: Annotated[int, Typed, NonNeg] = 20
    diff_line_threshold: Annotated[int, Typed, NonNeg] = 500
    turn_cap_large_file_threshold: Annotated[int, Typed, NonNeg] = 5000
    turn_cap_large_file_multiplier: Annotated[int, Typed, NonNeg] = 2
    turn_cap_max_multiplier: Annotated[int, Typed, NonNeg] = 3
    max_consecutive_turn_limit_misses: Annotated[int, Typed, NonNeg] = 3
    file_size_cap_lines: Annotated[int, Typed, NonNeg] = 0
    review_exec_rejection_max_resumes: Annotated[int, Typed, NonNeg] = 2


@dataclass(frozen=True)
class InfraBlockedConfig:
    enabled: Annotated[bool, Typed] = True
    instant_fail_seconds: Annotated[int, Typed, NonNeg] = 10
    annotation_patterns: Annotated[tuple[str, ...], Coerced] = (
        "the job was not started",
        "actions budget is preventing further use",
        "no runner matching",
        "usage limit",
    )
    persistence_passes: Annotated[int, Typed, NonNeg] = 3
    escalation_window_minutes: Annotated[int, Typed, NonNeg] = 60


@dataclass(frozen=True)
class AutoMergeConfig:
    enabled: bool = True
    strategy: str = "squash"
    admin: bool = False
    merge_flags: Annotated[tuple[str, ...], Coerced] = ()
    delete_branch: bool = True
    require_approved_review: bool = True
    required_checks: Annotated[tuple[str, ...], CoercedLenient] = ()
    failed_attempt_alarm: Annotated[int, Typed, BoolTolerant] = 3
    infra_rerun_attempt_cap: int = 2
    infra_rerun_backlog_defer_seconds: Annotated[int, Typed, NonNeg] = 900
    infra_blocked: InfraBlockedConfig = field(default_factory=InfraBlockedConfig)
    readiness_no_ci_minutes: Annotated[int, Typed, NonNeg] = 15
    ci_run_never_created_grace_minutes: Annotated[int, Typed, NonNeg] = 5
    update_branch_strategy: Annotated[str, NotNull] = "front_of_train"
    update_open_prs: str | bool | None = None
    require_current_base: bool = True
    mergequeue_label: Annotated[str | None, Typed, NonEmpty] = None
    mergequeue_skip_line_label: Annotated[str | None, Typed, NonEmpty] = "mergequeue-skip-line"
    queue_bot_login: Annotated[str | None, Typed, NonEmpty] = None
    mergequeue_wedge_hours: Annotated[float, Typed, NonNeg] = 24.0
    mergequeue_requeue_cap: Annotated[int, Typed, NonNeg] = 3
    honor_human_block: bool = True
    human_block_request_changes_pattern: Annotated[str, Typed, NonEmptyRaw, Regex] = (
        r"<!--\s*review-verdict:\s*request-changes\s*-->|\bverdict:\**\s*request[ -]changes\b"
    )
    human_block_approved_pattern: Annotated[str, Typed, NonEmptyRaw, Regex] = (
        r"<!--\s*review-verdict:\s*approved\s*-->|\bverdict:\**\s*approved\b"
    )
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

        for name in ("mergequeue_label", "mergequeue_skip_line_label", "queue_bot_login"):
            value = getattr(self, name)
            if isinstance(value, str):
                object.__setattr__(self, name, value.strip())
        if isinstance(self.mergequeue_wedge_hours, (int, float)):
            object.__setattr__(self, "mergequeue_wedge_hours", float(self.mergequeue_wedge_hours))

    def validate(self, config: OrchestratorConfig) -> None:
        if self.require_current_base and self.update_branch_strategy == "off":
            raise FieldError(
                "require_current_base",
                "false when update_branch_strategy is 'off' (a permanent merge deadlock: the "
                "base must be current but the branch is never synced); set "
                "require_current_base: false, or update_branch_strategy to 'front_of_train' "
                "or 'broadcast'",
                self.require_current_base,
            )
        for i, flag in enumerate(self.merge_flags or ()):
            if not str(flag).startswith("--"):
                raise FieldError(f"merge_flags[{i}]", "flag starting with '--'", flag)
        for i, flag in enumerate(self.merge_flags or ()):
            if str(flag).split("=", 1)[0] in ORCHESTRATOR_MANAGED_MERGE_FLAGS:
                raise FieldError(f"merge_flags[{i}]", "flag not managed by the orchestrator", flag)


@dataclass(frozen=True)
class PreflightConfig:
    disk_floor_gb: Annotated[int, Typed, NonNeg] = 10
    disk_floor_fatal: Annotated[bool, Typed] = True
    clock_max_skew_hours: Annotated[float, Typed, NonNeg] = 48.0
    clock_sanity_fatal: Annotated[bool, Typed] = False
    venv_identity_fatal: Annotated[bool, Typed] = True
    config_freshness_fatal: Annotated[bool, Typed] = False
    git_identity_fatal: Annotated[bool, Typed] = True


@dataclass(frozen=True)
class RuntimeConfig:
    state_dir: str = layout.DEFAULT_STATE_DIR
    preflight: PreflightConfig = field(default_factory=PreflightConfig)
    prompts_dir: str | None = None
    throttle_error_markers: Annotated[tuple[str, ...], Typed] = (
        "Reached overall message rate limit",
        "rate limit",
        "too many requests",
        "usage limit",
        "hit your session limit",
    )
    session_limit_markers: Annotated[tuple[str, ...], Typed] = ("hit your session limit",)
    quota_error_markers: Annotated[tuple[str, ...], Typed] = (
        "usage quota has been exhausted",
        "quota exceeded",
        "usage limit",
        "GoUsageLimitError",
        "FreeUsageLimitError",
    )
    gh_max_retries: Annotated[int, Typed, BoolTolerant] = 3
    gh_retry_base_seconds: Annotated[float, Typed, BoolTolerant] = 1.0
    gh_timeout_seconds: Annotated[float, Typed, Positive] = 30.0
    gh_long_call_timeout_seconds: Annotated[float, Typed, Positive] = 120.0
    gh_circuit_breaker: GhCircuitBreakerConfig = field(default_factory=GhCircuitBreakerConfig)
    gh_transport: Annotated[str, Typed, OneOf("http", "gh")] = "http"
    pr_create_retry_max_attempts: Annotated[int, Typed, BoolTolerant] = 3
    pr_create_retry_base_seconds: Annotated[float, Typed, BoolTolerant] = 10.0
    graphql_rate_limit_threshold: Annotated[int, Typed, BoolTolerant, NonNeg] = 1500
    graphql_scan_reserve: Annotated[int, Typed, BoolTolerant, NonNeg] = 800
    graphql_floor_reserve: Annotated[int, Typed, BoolTolerant, NonNeg] = 300
    github_budget_governor: Annotated[bool, Typed] = True
    gh_primary_limit_max_wait_seconds: Annotated[float, Typed, BoolTolerant, NonNeg] = 30.0
    event_ring_size: Annotated[int, Typed, AtLeastOne] = 2000
    operator_worktree_roots: Annotated[tuple[str, ...], Typed, NotNull] = (".claude/worktrees",)
    throttle_resume_margin_s: Annotated[int, Typed, BoolTolerant, NonNeg] = 90
    escalated_label_repair_max_per_pass: Annotated[int, Typed, NonNeg] = 10
    fleet_registry_stale_grace_days: Annotated[int, Typed, NonNeg] = 7
    status_snapshot_ttl_seconds: Annotated[int, Typed, NonNeg] = 900
    config_retirement_quiet_days: Annotated[float, Typed, NonNeg] = 7


_DEFAULT_CLAUDE_MODEL: str = "claude-sonnet-5-5"


@dataclass(frozen=True)
class DevinConfig:
    session_manifest: str = ""
    session_results: str = ""
    dispatch_command: Annotated[
        str | tuple[str, ...], CommandTemplate({"prompt_path", "issue_number", "branch"})
    ] = ""
    command_timeout_seconds: int = 300
    sessions_dir: str = ""
    shell_command: Annotated[
        tuple[str, ...],
        CommandTemplate({"prompt_path", "issue_number", "branch", "model_args"}),
    ] = ()
    worker_model: str = ""
    venv_source: str | None = None
    worker_env: Annotated[dict[str, str], Coerced] = field(default_factory=dict)


@dataclass(frozen=True)
class ClaudeCodeConfig:
    effort: Annotated[str, Typed] = ""
    command: Annotated[
        tuple[str, ...], CommandTemplate({"prompt_path", "issue_number", "branch"})
    ] = ()
    worktrees_dir: str | None = None
    host_io_worktrees: Annotated[bool, Typed] = True
    venv_source: str | None = None
    worker_env: Annotated[dict[str, str], Coerced] = field(default_factory=dict)
    tee_stream_json: bool = True
    worker_tools: Annotated[str, Typed] = "Bash,Read,Edit,Write,Grep,Glob,Monitor,TaskStop"
    reviewer_tools: Annotated[str, Typed] = "Bash,Read,Grep,Glob,Write"
    isolate_mcp: Annotated[bool, Typed] = True


@dataclass(frozen=True)
class ApiProviderConfig:
    base_url: Annotated[str, Typed, NonEmptyRaw]
    api_key_env: Annotated[str, Typed, NonEmptyRaw]
    model: Annotated[str, Typed, NonEmptyRaw]
    input_usd_per_mtok: Annotated[float, Typed]
    output_usd_per_mtok: Annotated[float, Typed]
    cached_input_usd_per_mtok: Annotated[float, Typed, NotNull] = 0.0


@dataclass(frozen=True)
class ApiBudgetConfig:
    max_usd_per_session: Annotated[float, Typed, NonNeg, NotNull] = 0.0
    preflight_reserve_usd: Annotated[float, Typed, NonNeg, NotNull] = 1.0
    max_usd_per_day: Annotated[float, Typed, NonNeg, NotNull] = 5.0
    lifetime_usd: Annotated[float, Typed, NonNeg, NotNull] = 15.0


@dataclass(frozen=True)
class ApiWorkerConfig:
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
    harness: str = "manual"
    model: Annotated[str, Typed, NotNull] = ""
    fallbacks: Annotated[tuple[RoleEntry, ...], Verbatim] = ()
    chain = property(chain_of)


@dataclass(frozen=True)
class ReviewerRoleConfig:
    harness: Annotated[str, Typed, NotNull, OneOf(*sorted(REVIEWER_HARNESSES))] = "claude-code"
    model: Annotated[str, Typed, NotNull] = _DEFAULT_CLAUDE_MODEL
    effort: Annotated[str, Typed, NotNull] = ""
    effort_experiment_fraction: Annotated[float, Typed, NotNull, InRange(0.0, 1.0)] = 0.0
    effort_experiment_salt: Annotated[str, Typed, NotNull] = ""
    fallbacks: Annotated[
        tuple[RoleEntry, ...],
        NullIsDefault,
        role_entries(REVIEWER_HARNESSES, allow_effort=True),
    ] = ()
    chain = property(chain_of)

    def validate(self, config: OrchestratorConfig) -> None:
        if self.effort_experiment_fraction > 0.0 and not self.effort:
            raise FieldError(
                "effort",
                "a treatment effort string (e.g. 'high') when effort_experiment_fraction is "
                f"{self.effort_experiment_fraction}",
                self.effort,
            )


@dataclass(frozen=True)
class RescueConfig:
    enabled: Annotated[bool, Typed] = False
    worker_adapter: Annotated[str, Typed] = "claude-code"
    worker_model: Annotated[str, Typed] = "claude-opus-5-5"
    reviewer_adapter: Annotated[str, Typed] = "devin"
    reviewer_model: Annotated[str, Typed] = "codex"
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
    enabled: bool = True
    stall_minutes: int = 20
    redispatch_window_minutes: int = 240
    max_auto_redispatch: int = 3
    terminal_error_markers: Annotated[tuple[str, ...], Typed] = (
        "Error: A tool was rejected",
        "Error: Agent error:",
    )
    wall_clock_minutes: int = 240
    wall_clock_kill: bool = False
    loop_stall_multiplier: int = 2
    loop_kill: bool = False
    cost_budget_usd: Annotated[float | None, Typed, BoolTolerant] = None
    token_budget: Annotated[int | None, Typed, BoolTolerant] = None
    cost_budget_action: Annotated[str, Typed, OneOf("warn", "kill")] = "warn"
    launch_stall_grace_minutes: Annotated[int, Typed, BoolTolerant] = 5
    rate_limit_defer_enabled: Annotated[bool, Typed] = True
    rate_limit_defer_slack_minutes: Annotated[int, Typed, BoolTolerant] = 2
    max_inconclusive_probe_deferrals: Annotated[int, Typed, BoolTolerant] = 3
    pre_review_rework_stale_minutes: Annotated[int, Typed, BoolTolerant] = 30
    worktree_mtime_enabled: Annotated[bool, Typed] = True
    worktree_mtime_threshold_minutes: Annotated[int, Typed, BoolTolerant] = 45
    worktree_mtime_max_depth: Annotated[int, Typed, BoolTolerant] = 4
    worktree_mtime_exclude_dirs: Annotated[tuple[str, ...], Typed] = (".git", ".venv")
    dead_dispatched_reap_minutes: int = 60
    max_foreign_writer_reaps: int = 2
    worker_outcome_finalize_minutes: Annotated[int, Typed, NonNeg] = 15
    apply_rework_outcome_on_every_route: Annotated[bool, Typed] = True


@dataclass(frozen=True)
class WorktreeReclamationConfig:
    enabled: Annotated[bool, Typed] = True
    interval_minutes: Annotated[int, Typed, AtLeastOne] = 60


@dataclass(frozen=True)
class TestAdequacyConfig:
    __test__ = False

    enabled: Annotated[bool, Typed] = False
    min_product_lines: Annotated[int, Typed, BoolTolerant] = 10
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
    coverage_enabled: Annotated[bool, Typed] = False
    coverage_command: Annotated[tuple[str, ...], Typed] = ()
    min_diff_coverage: Annotated[float, Typed, BoolTolerant] = 0.0


@dataclass(frozen=True)
class CoverageProbeConfig:
    enabled: Annotated[bool, Typed] = False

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
    branch_to_assert_ratio_threshold: Annotated[float, Typed, BoolTolerant] = 4.0

    check_unwired_symbols: Annotated[bool, Typed] = True
    private_name_prefix: Annotated[str, Typed] = "_"


@dataclass(frozen=True)
class FleetConfig:
    global_max_concurrent_sessions: Annotated[int, Typed, BoolTolerant] = 0
    global_max_concurrent_reviews: Annotated[int, Typed, NonNeg] = 0
    launch_lock_wait_seconds: Annotated[float, Typed, NonNeg, Finite] = 10.0
    max_concurrent_sessions_by_harness: Mapping[str, int] = field(default_factory=dict)
    harness_auth_block_enabled: Annotated[bool, Typed] = True
    retired: Annotated[bool, Typed] = False

    def __post_init__(self) -> None:
        key = "max_concurrent_sessions_by_harness"
        object.__setattr__(self, key, freeze_harness_caps(getattr(self, key)))


@dataclass(frozen=True)
class NotifyConfig:
    enabled: bool = False
    sink: str = "file"
    webhook_url: str = ""
    shell_command: Annotated[tuple[str, ...], CoercedLenient] = ()
    file_path: str = ""


LOCAL_WORKER_TEMPLATE = "worker_local.md"
LOCAL_REWORK_TEMPLATE = "rework_local.md"


@dataclass(frozen=True)
class LocalIssuesConfig:
    enabled: Annotated[bool, Typed] = False
    issues_dir: Annotated[str, Typed, NonEmpty, RelativePath] = "docs/issues"
    commit_writes: Annotated[bool, Typed] = True


@dataclass(frozen=True)
class LocalLaneConfig:
    kill_switch_stall_hours: Annotated[float, Typed, NonNeg] = 12.0


@dataclass(frozen=True)
class RunnersConfig:
    enabled: Annotated[bool, Typed] = False
    cancel_superseded_main_runs: Annotated[bool, Typed] = False
    default_branch: Annotated[str, Typed] = "main"
    workflow_name: Annotated[str, Typed] = ""
    fleet_autoscale_prologue: bool = False


@dataclass(frozen=True)
class MainCiReclaimConfig:
    enabled: Annotated[bool, Typed] = True
    workflow_filename: Annotated[str, Typed] = "ci.yml"


@dataclass(frozen=True)
class SupervisorConfig:
    poll_interval_seconds: Annotated[int, Typed, BoolTolerant] = 20
    full_pass_interval_seconds: Annotated[int, Typed, BoolTolerant] = 300
    active_cooldown_seconds: Annotated[int, Typed, BoolTolerant] = 30
    max_runtime_minutes: Annotated[int, Typed, BoolTolerant] = 0


@dataclass(frozen=True)
class SignatureRule:
    pattern: Annotated[str, Typed, NonEmptyRaw, Regex]
    kind: Annotated[str, Typed, NonEmptyRaw]


@dataclass(frozen=True)
class PostMortemConfig:
    enabled: Annotated[bool, Typed] = True
    db_path: Annotated[str, Typed] = ""
    message_node_limit: Annotated[int, Typed, BoolTolerant] = 10
    match_window_margin_seconds: Annotated[int, Typed, BoolTolerant] = 120
    unparseable_started_at_lookback_seconds: Annotated[int, Typed, BoolTolerant] = 21600
    signature_rules: tuple[SignatureRule, ...] = (
        SignatureRule(pattern=r"Tool blocked:", kind="worker_blocked"),
        SignatureRule(pattern=r"decision\s*:\s*block", kind="worker_blocked"),
        SignatureRule(pattern=r"A tool was rejected by the user", kind="worker_blocked"),
    )
    temp_copy_max_bytes: int = 256 * 1024 * 1024
    temp_copy_reclaim_max_age_hours: int = 2


@dataclass(frozen=True)
class HeartbeatConfig:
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
    test_slots: Annotated[SlotPoolConfig, HostWideOnly] = field(default_factory=SlotPoolConfig)
    dashboard: Annotated[DashboardConfig, HostWideOnly] = field(default_factory=DashboardConfig)
    foreman: Annotated[ForemanConfig, HostWideOnly, Check(check_role_chain)] = field(
        default_factory=ForemanConfig
    )
    post_mortem: PostMortemConfig = field(default_factory=PostMortemConfig)
    heartbeat: HeartbeatConfig = field(default_factory=HeartbeatConfig)

    sources: tuple[str, ...] = field(default=(), compare=False, metadata={"provenance": True})


def default_config_path(repo_root: Path) -> Path:
    return repo_root / DEFAULT_CONFIG_FILENAME


def find_config_path(repo_root: Path, explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit
    candidate = default_config_path(repo_root)
    return candidate if candidate.exists() else None


def _section(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key, {})
    return value if isinstance(value, dict) else {}


_RETIRED_KEYS: Mapping[str, frozenset[str]] = MappingProxyType({"labels": frozenset({"blocked"})})


def _scoped_raw(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    retired = _RETIRED_KEYS.get(name, frozenset())
    kept = {k: v for k, v in raw.items() if k not in retired}
    if name == "deescalation":
        return project_scoped_keys(DeescalationConfig, kept)
    return kept


def known_config_sections() -> frozenset[str]:
    return frozenset(
        f.name for f in fields(OrchestratorConfig) if not f.metadata.get("provenance")
    )


def build_config_from_data(data: dict[str, Any]) -> OrchestratorConfig:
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
    if local_issues.enabled and "worker_template" not in _section(data, "dispatch"):
        built["dispatch"] = replace(built["dispatch"], worker_template=LOCAL_WORKER_TEMPLATE)
    if local_issues.enabled and "rework_template" not in _section(data, "dispatch"):
        built["dispatch"] = replace(built["dispatch"], rework_template=LOCAL_REWORK_TEMPLATE)
    if local_issues.enabled and "enabled" not in _section(data, "review_dispatch"):
        built["review_dispatch"] = replace(built["review_dispatch"], enabled=True)
    config = OrchestratorConfig(**built)
    run_section_hooks(config)
    return config


def load_config(path: Path | None = None) -> OrchestratorConfig:
    source_path = path if path is not None and path.exists() else None
    raw = (
        yaml.safe_load(source_path.read_text(encoding="utf-8")) if source_path is not None else {}
    )
    data = raw if isinstance(raw, dict) else {}
    config = replace(
        build_config_from_data(data),
        sources=(str(source_path),) if source_path is not None else (),
    )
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
