from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class HarnessCapabilities:
    worker: bool
    review: bool
    adapter_kind: str
    skill_dirs: tuple[str, ...] = ()
    requires_model: bool = False
    remote: bool = False


HARNESS_REGISTRY: dict[str, HarnessCapabilities] = {
    "claude-code": HarnessCapabilities(
        worker=True, review=True, adapter_kind="claude-code", skill_dirs=(".claude/skills",)
    ),
    "devin-shell": HarnessCapabilities(
        worker=True,
        review=True,
        adapter_kind="devin",
        skill_dirs=(".devin/skills", ".claude/skills"),
    ),
    "api": HarnessCapabilities(worker=True, review=True, adapter_kind="api"),
    "opencode": HarnessCapabilities(
        worker=True,
        review=True,
        adapter_kind="opencode",
        skill_dirs=(".opencode/skills", ".claude/skills"),
        requires_model=True,
    ),
    "claude-cloud": HarnessCapabilities(
        worker=True,
        review=False,
        adapter_kind="claude-cloud",
        skill_dirs=(".claude/skills",),
        remote=True,
    ),
    "command": HarnessCapabilities(worker=True, review=False, adapter_kind="command"),
    "manual": HarnessCapabilities(worker=True, review=False, adapter_kind="manual"),
}

WORKER_HARNESSES: frozenset[str] = frozenset(
    name for name, cap in HARNESS_REGISTRY.items() if cap.worker
)

REVIEWER_HARNESSES: frozenset[str] = frozenset(
    name for name, cap in HARNESS_REGISTRY.items() if cap.review
)

REVIEWER_ADAPTER_KINDS: frozenset[str] = frozenset(
    cap.adapter_kind for cap in HARNESS_REGISTRY.values() if cap.review
)


def remote_adapter_kinds() -> frozenset[str]:
    return frozenset(cap.adapter_kind for cap in HARNESS_REGISTRY.values() if cap.remote)
