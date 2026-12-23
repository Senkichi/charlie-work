from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated

from .config_validation import NonEmpty, NotNull, NullIsDefault, OneOf, Positive, Typed
from .harnesses import REVIEWER_HARNESSES
from .role_chain import RoleEntry, chain_of, role_entries

FOREMAN_DEFAULT_MODEL = "claude-sonnet-5-5"

FOREMAN_DEFAULT_TOOLS = "Read,Grep,Glob"


@dataclass(frozen=True)
class ForemanBreakerConfig:
    sample: Annotated[int, Typed, Positive] = 10
    ratio: Annotated[float, Typed, Positive] = 1.5
    baseline_sample: Annotated[int, Typed, Positive] = 50


@dataclass(frozen=True)
class ForemanConfig:
    enabled: Annotated[bool, Typed] = True
    harness: Annotated[str, Typed, NotNull, OneOf(*sorted(REVIEWER_HARNESSES))] = "claude-code"
    model: Annotated[str, Typed, NotNull] = FOREMAN_DEFAULT_MODEL
    fallbacks: Annotated[
        tuple[RoleEntry, ...],
        NullIsDefault,
        role_entries(REVIEWER_HARNESSES, allow_effort=False),
    ] = ()
    tools: Annotated[str, Typed, NotNull, NonEmpty] = FOREMAN_DEFAULT_TOOLS
    max_model_turns: Annotated[int, Typed, Positive] = 40
    pass_interval_minutes: Annotated[int, Typed, Positive] = 5
    decide_timeout_seconds: Annotated[int, Typed, Positive] = 1800
    breaker: Annotated[ForemanBreakerConfig, NullIsDefault] = field(
        default_factory=ForemanBreakerConfig
    )
    chain = property(chain_of)
