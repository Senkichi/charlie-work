from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any


def _empty_mapping() -> Mapping[str, int]:
    return MappingProxyType({})


@dataclass(frozen=True)
class ConcurrencyGovernorResult:
    clamped: bool
    max_concurrent: int
    live_count: int
    available_slots: int
    dispatch_limit: int
    fleet_live_count: int = 0
    fleet_max: int = 0
    open_pr_count: int = 0
    open_pr_max: int = 0
    ci_headroom: int | None = None
    ci_headroom_ratio: float = 0.0
    host_load_max_pytest_processes: int = 0
    host_load_max_pytest_trees: int = 0
    host_load_pytest_processes: int | None = None
    host_load_pytest_trees: int | None = None
    clamped_by: str | None = None
    harness_caps: Mapping[str, int] = field(default_factory=_empty_mapping)
    harness_live_counts: Mapping[str, int] = field(default_factory=_empty_mapping)
    requested_limit: int | None = None
    remote_free: int = 0
    host_dispatch_limit: int | None = None

    @property
    def enabled(self) -> bool:
        return self.max_concurrent > 0

    @property
    def fleet_enabled(self) -> bool:
        return self.fleet_max > 0

    @property
    def harness_enabled(self) -> bool:
        return bool(self.harness_caps)

    def harness_available(self, harness: str) -> int | None:
        cap = self.harness_caps.get(harness)
        if cap is None:
            return None
        return max(0, cap - self.harness_live_counts.get(harness, 0))

    def remote_limit(self) -> tuple[int, str | None] | None:
        if self.requested_limit is None:
            return None
        limit, term = self.requested_limit, None
        bounds: list[tuple[str, int | None]] = [
            ("max_concurrent", self.available_slots if self.enabled else None),
            (
                "open_pr_max",
                max(0, self.open_pr_max - self.open_pr_count) if self.open_pr_enabled else None,
            ),
            ("ci_headroom", self.ci_headroom),
        ]
        for name, bound in bounds:
            if bound is not None and bound < limit:
                limit, term = bound, name
        return limit, term

    def on_remote_budget(self) -> ConcurrencyGovernorResult:
        remote = self.remote_limit()
        if remote is None or remote[0] <= self.dispatch_limit:
            return self
        limit, term = remote
        return replace(
            self,
            dispatch_limit=limit,
            clamped=term is not None,
            clamped_by=term,
            host_dispatch_limit=self.dispatch_limit,
        )

    @property
    def fresh_wave_limit(self) -> int:
        remote = self.remote_limit()
        if remote is None:
            return self.dispatch_limit
        return max(self.dispatch_limit, min(remote[0], self.remote_free))

    @property
    def open_pr_enabled(self) -> bool:
        return self.open_pr_max > 0

    @property
    def ci_headroom_enabled(self) -> bool:
        return self.ci_headroom_ratio > 0

    @property
    def host_load_enabled(self) -> bool:
        return self.host_load_max_pytest_processes > 0 or self.host_load_max_pytest_trees > 0

    @property
    def any_term_enabled(self) -> bool:
        return (
            self.enabled
            or self.fleet_enabled
            or self.open_pr_enabled
            or self.ci_headroom_enabled
            or self.host_load_enabled
            or self.harness_enabled
        )

    def report_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "concurrency_limit": self.max_concurrent,
            "live_session_count": self.live_count,
            "available_slots": self.available_slots,
        }
        if self.fleet_enabled:
            fields["fleet_concurrency_limit"] = self.fleet_max
            fields["fleet_live_session_count"] = self.fleet_live_count
        if self.harness_enabled:
            fields["harness_concurrency_limits"] = dict(self.harness_caps)
            fields["harness_live_session_counts"] = {
                harness: self.harness_live_counts.get(harness, 0) for harness in self.harness_caps
            }
        if self.open_pr_enabled:
            fields["open_pr_count"] = self.open_pr_count
            fields["open_pr_max"] = self.open_pr_max
        if self.ci_headroom_enabled:
            fields["ci_headroom"] = self.ci_headroom
            fields["ci_headroom_ratio"] = self.ci_headroom_ratio
        if self.host_load_enabled:
            fields["host_load_max_pytest_processes"] = self.host_load_max_pytest_processes
            fields["host_load_max_pytest_trees"] = self.host_load_max_pytest_trees
            fields["host_load_pytest_processes"] = self.host_load_pytest_processes
            fields["host_load_pytest_trees"] = self.host_load_pytest_trees
        if self.host_dispatch_limit is not None:
            fields["host_dispatch_limit"] = self.host_dispatch_limit
        if self.clamped_by is not None:
            fields["clamped_by"] = self.clamped_by
        return fields
