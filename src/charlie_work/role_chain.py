from __future__ import annotations

import hashlib
import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Annotated, Any

from .config_validation import Entries, FieldError, NotNull, NullIsDefault, OneOf, Typed
from .harnesses import HARNESS_REGISTRY

logger = logging.getLogger(__name__)

MAX_FALLBACKS = 3

_NON_SESSION_HARNESSES = frozenset({"manual", "command"})


@dataclass(frozen=True)
class RoleEntry:
    harness: Annotated[str, Typed]
    model: Annotated[str, Typed, NullIsDefault] = ""
    effort: Annotated[str, Typed, NullIsDefault] = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.harness, self.model)

    def to_payload(self) -> dict[str, str]:
        return {"harness": self.harness, "model": self.model}


def ledger_key(entry: RoleEntry, config: Any) -> tuple[str, str]:
    capabilities = HARNESS_REGISTRY.get(entry.harness)
    if capabilities is None or not capabilities.remote:
        return entry.key
    task = str(config.cloud.trigger_id).strip()
    return (entry.harness, "task:" + hashlib.sha256(task.encode("utf-8")).hexdigest()[:12])


def ledger_keys(chain: Sequence[RoleEntry], config: Any) -> tuple[tuple[str, str], ...]:
    return tuple(ledger_key(entry, config) for entry in chain)


def chain_of(role: Any) -> tuple[RoleEntry, ...]:
    primary = RoleEntry(role.harness, role.model, str(getattr(role, "effort", "") or ""))
    return (primary, *tuple(getattr(role, "fallbacks", ()) or ()))


def role_entries(harnesses: Collection[str], *, allow_effort: bool) -> Entries:
    return Entries(
        max_len=MAX_FALLBACKS,
        forbid=() if allow_effort else ("effort",),
        harness=(Typed, NotNull, OneOf(*sorted(harnesses))),
    )


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def check_role_chain(role: Any, config: Any = None) -> None:  # noqa: ARG001 (Check signature)
    entries = tuple(role.fallbacks or ())
    chain = (RoleEntry(_text(role.harness), _text(role.model)), *entries)
    for index, entry in enumerate(chain):
        capabilities = HARNESS_REGISTRY.get(entry.harness)
        if capabilities is not None and capabilities.requires_model and not entry.model.strip():
            raise FieldError(
                "model" if index == 0 else f"fallbacks[{index - 1}].model",
                f"a non-empty model (harness {entry.harness!r} has no default model)",
                entry.model,
            )
    if not entries:
        return
    for index, entry in enumerate(chain):
        if entry.harness in _NON_SESSION_HARNESSES:
            raise FieldError(
                "harness" if index == 0 else f"fallbacks[{index - 1}].harness",
                "a harness that records sessions in a role chain with fallbacks "
                f"(not {', '.join(sorted(_NON_SESSION_HARNESSES))}: a quota "
                "restriction cannot be recorded against them)",
                entry.harness,
            )
    seen: set[tuple[str, str]] = set()
    for index, entry in enumerate(chain):
        if entry.key in seen:
            raise FieldError(
                f"fallbacks[{index - 1}]",
                "a (harness, model) pair not already in the role chain",
                entry.key,
            )
        seen.add(entry.key)


def check_reviewer_role_chain(reviewer: Any, config: Any) -> None:
    check_role_chain(reviewer)
    warn_same_family(config.worker, reviewer)


_FAMILY_PREFIXES: tuple[tuple[str, str], ...] = (
    ("claude", "anthropic"),
    ("opus", "anthropic"),
    ("sonnet", "anthropic"),
    ("haiku", "anthropic"),
    ("swe-", "cognition"),
    ("gpt", "openai"),
    ("codex", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("o4", "openai"),
    ("gemini", "google"),
    ("kimi", "moonshot"),
    ("glm", "zhipu"),
    ("qwen", "alibaba"),
    ("deepseek", "deepseek"),
)


def model_family(entry: RoleEntry) -> str | None:
    model = entry.model.strip().lower().rpartition("/")[2]
    if not model:
        return "anthropic" if entry.harness == "claude-code" else None
    for prefix, family in _FAMILY_PREFIXES:
        if model.startswith(prefix):
            return family
    return None


def same_family_pairs(
    worker_chain: tuple[RoleEntry, ...], reviewer_chain: tuple[RoleEntry, ...]
) -> list[tuple[int, int, str]]:
    pairs: list[tuple[int, int, str]] = []
    for w_index, w_entry in enumerate(worker_chain):
        w_family = model_family(w_entry)
        if w_family is None:
            continue
        for r_index, r_entry in enumerate(reviewer_chain):
            if w_index == 0 and r_index == 0:
                continue
            if model_family(r_entry) == w_family:
                pairs.append((w_index, r_index, w_family))
    return pairs


_WARNED: set[str] = set()


def warn_same_family(worker: Any, reviewer: Any) -> None:
    worker_chain, reviewer_chain = chain_of(worker), chain_of(reviewer)
    for w_index, r_index, family in same_family_pairs(worker_chain, reviewer_chain):
        w_entry, r_entry = worker_chain[w_index], reviewer_chain[r_index]
        message = (
            f"role chain: worker entry {w_index} ({w_entry.harness}/{w_entry.model or '-'}) "
            f"and reviewer entry {r_index} ({r_entry.harness}/{r_entry.model or '-'}) are "
            f"both {family}-family models; worker and reviewer should differ in family"
        )
        if message not in _WARNED:
            _WARNED.add(message)
            logger.warning(message)
