"""``ConcurrencyGovernorResult`` value type (wave D5b).

A leaf module: stdlib only, so both ``workflow`` (re-export) and
``orchestration.reap_dispatch`` (sole constructor) can import it with no cycle.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any


def _empty_mapping() -> Mapping[str, int]:
    return MappingProxyType({})


@dataclass(frozen=True)
class ConcurrencyGovernorResult:
    """Result of applying concurrency governor to a dispatch limit.

    This encapsulates the concurrency limiting logic and ensures all related
    fields are bound together, eliminating Pyright's reportPossiblyUnbound
    warnings for live_count.
    """

    clamped: bool
    max_concurrent: int
    live_count: int
    available_slots: int
    dispatch_limit: int
    fleet_live_count: int = 0
    fleet_max: int = 0
    # Issue #1129: open-PR backpressure fields. Populated only when the
    # governor was called with ``apply_open_pr_backpressure=True`` (fresh-issue
    # dispatch) and ``dispatch.max_open_agent_prs`` is > 0. Left at 0 for
    # rework/recovery/loop paths, which are exempt from this clamp.
    open_pr_count: int = 0
    open_pr_max: int = 0
    # Issue #1770: CI-capacity headroom fields. ``ci_headroom_ratio`` mirrors
    # ``open_pr_max``'s exemption -- populated only for the same
    # ``apply_open_pr_backpressure=True`` (fresh-issue) call, 0.0 for
    # rework/recovery/loop paths regardless of the configured ratio.
    # ``ci_headroom`` is the ``ci_headroom_available()`` reading: ``None``
    # when the ratio is 0 (clamp off) or the data could not be trusted this
    # pass (fail-open -- see ``ci_headroom``'s docstring), an
    # int otherwise.
    ci_headroom: int | None = None
    ci_headroom_ratio: float = 0.0
    # Issue #1843: host-load backpressure fields. Unlike the two fields above
    # this term applies to EVERY governor caller (loop wave budget, rework,
    # fresh dispatch) -- a worker launch adds real host load regardless of
    # lane. ``host_load_pytest_processes``/``host_load_pytest_trees`` are the
    # ``host_load.measure_host_load`` reading for this call: ``None`` when
    # both knobs are 0 (off), when the running limit was already 0 (no launch
    # could happen, so no probe), or when the probe itself failed (fail-open
    # -- see host_load.py), ints otherwise. Issue #1903 split the term into
    # two knobs: ``host_load_max_pytest_trees`` (the governor -- clamps by
    # suite headroom ``cap - live_trees``) and ``host_load_max_pytest_processes``
    # (the fan-out brake -- strict ``>`` trip to 0 on abnormal ``-n`` width).
    # Issue #1943: both reported counts are scoped to
    # orchestrator-attributable trees (any member/ancestor command line
    # referencing a managed state/worktree path) -- CI-runner and other
    # foreign suites feed neither count.
    host_load_max_pytest_processes: int = 0
    host_load_max_pytest_trees: int = 0
    host_load_pytest_processes: int | None = None
    host_load_pytest_trees: int | None = None
    # Which term actually bound ``dispatch_limit`` this call, e.g.
    # "ci_headroom", "open_pr_max", "fleet_max", "max_concurrent",
    # "host_load", or ``None`` when nothing clamped. The terms apply in
    # sequence, each only tightening (never loosening) the running limit, so
    # whichever term last reduced it is the true binding constraint -- this
    # is what makes a "0 dispatched" pass explainable from the event alone
    # instead of requiring a reader to redo the min() by hand
    # (zero-dispatch-is-a-capacity-question-first).
    clamped_by: str | None = None
    # Issue #2757: per-harness ceilings (``fleet_harness_caps.effective_harness_caps``)
    # and the fleet-wide live count behind each, both keyed by HARNESS name (the
    # live count is derived from sidecar ``adapter_kind`` through the harness
    # registry). Empty -- the default and the unconfigured case -- means the term is
    # off and nothing about the report changes. The governor only MEASURES these:
    # which harness a launch lands on is decided by the role-chain selection in
    # ``worker_launch_gate.issue_worker_launch_permit``, which reads them back via
    # :meth:`harness_available` and sets ``clamped_by="harness_max"`` when it binds.
    harness_caps: Mapping[str, int] = field(default_factory=_empty_mapping)
    harness_live_counts: Mapping[str, int] = field(default_factory=_empty_mapping)
    # The limit the caller asked for, before any term; ``None`` on a result not built
    # by the governor. With ``remote_free`` (free slots summed over
    # ``fleet_harness_caps.leading_remote_harnesses``, the remote harnesses ahead of
    # the worker chain's first entry on this host) it is what :meth:`remote_limit` and
    # :attr:`fresh_wave_limit` are derived from.
    requested_limit: int | None = None
    remote_free: int = 0
    # Set by :meth:`on_remote_budget`: the limit the host terms left, kept beside the
    # wider ``dispatch_limit`` so a launch that does land on this host stays inside it.
    host_dispatch_limit: int | None = None

    @property
    def enabled(self) -> bool:
        """Return True if the governor is enabled (max_concurrent > 0)."""
        return self.max_concurrent > 0

    @property
    def fleet_enabled(self) -> bool:
        """Return True if the fleet governor is enabled (fleet_max > 0)."""
        return self.fleet_max > 0

    @property
    def harness_enabled(self) -> bool:
        """Return True if any per-harness ceiling is configured."""
        return bool(self.harness_caps)

    def harness_available(self, harness: str) -> int | None:
        """Free slots under ``harness``'s ceiling; ``None`` when it has none."""
        cap = self.harness_caps.get(harness)
        if cap is None:
            return None
        return max(0, cap - self.harness_live_counts.get(harness, 0))

    def remote_limit(self) -> tuple[int, str | None] | None:
        """The limit for a session that runs off this host, and the term that bound it.

        The request less the terms that follow a session wherever it runs: the
        per-repo cap, open-PR backpressure and CI headroom. ``fleet_max`` and the
        host-load term protect this machine and are left out. ``None`` when the
        request is unknown.
        """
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
        """This result re-based on :meth:`remote_limit`, for a launch on a remote harness.

        Unchanged when the host terms did not bind (the remote limit is no wider).
        Otherwise ``dispatch_limit``, ``clamped`` and ``clamped_by`` describe the
        remote limit and ``host_dispatch_limit`` keeps what the host terms left.
        """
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
        """The loop's budget for the fresh lane: ``dispatch_limit``, or the free remote slots.

        A host with no room still has a fresh wave when a remote harness does; the
        lane's own permit decides, per role-chain entry, which limit a launch gets.
        """
        remote = self.remote_limit()
        if remote is None:
            return self.dispatch_limit
        return max(self.dispatch_limit, min(remote[0], self.remote_free))

    @property
    def open_pr_enabled(self) -> bool:
        """Return True if the open-PR backpressure clamp is enabled (open_pr_max > 0)."""
        return self.open_pr_max > 0

    @property
    def ci_headroom_enabled(self) -> bool:
        """Return True if the CI-headroom clamp is enabled (ci_headroom_ratio > 0)."""
        return self.ci_headroom_ratio > 0

    @property
    def host_load_enabled(self) -> bool:
        """Return True if the host-load clamp is enabled (either knob > 0)."""
        return self.host_load_max_pytest_processes > 0 or self.host_load_max_pytest_trees > 0

    @property
    def any_term_enabled(self) -> bool:
        """Return True if any governor term is enabled.

        Single point of enforcement (issue #1770 review finding 1): every
        call site that decides whether to splat ``report_fields()`` into a
        ``CommandResult.data`` dict must gate on this property, never on a
        hand-written ``or``-chain of the individual ``*_enabled`` flags. A
        hand-written chain silently stops covering new terms the moment one
        is added -- exactly what happened when ``ci_headroom_enabled`` shipped
        without being added to the ten pre-existing
        ``gov.enabled or gov.fleet_enabled or gov.open_pr_enabled`` sites, so
        a repo that opted into *only* the CI-headroom clamp (the other three
        left at 0, precisely the "opt into just the new clamp" rollout the
        config comment advertises) got its ``dispatch_limit`` clamped to 0
        with no ``ci_headroom``/``clamped_by`` field in the result to explain
        why. Deriving this from the flags themselves means the next new term
        cannot repeat that gap.
        """
        return (
            self.enabled
            or self.fleet_enabled
            or self.open_pr_enabled
            or self.ci_headroom_enabled
            or self.host_load_enabled
            or self.harness_enabled
        )

    def report_fields(self) -> dict[str, Any]:
        """Return the fields to include in CommandResult.data when clamped."""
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
