from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated

from .cloud_session.billing import is_billing_variable
from .config_validation import Coerced, CommandTemplate, NonNeg, Positive, Typed


@dataclass(frozen=True)
class CloudConfig:
    enabled: Annotated[bool, Typed] = True
    max_concurrent_sessions: Annotated[int, Typed, NonNeg] = 5
    command: Annotated[tuple[str, ...], CommandTemplate(())] = ()
    poll_seconds: Annotated[int, Typed, Positive] = 60
    max_session_minutes: Annotated[int, Typed, Positive] = 120
    worker_env: Annotated[dict[str, str], Coerced] = field(default_factory=dict)
    trigger_id: Annotated[str, Typed] = ""
    fire_token_env: Annotated[str, Typed] = ""
    launch_prefix: Annotated[tuple[str, ...], CommandTemplate(())] = ()
    strip_session_footer: Annotated[bool, Typed] = True
    allow_public_repo: Annotated[bool, Typed] = False

    @property
    def has_launch_wrapper(self) -> bool:
        return bool(self.launch_prefix) and bool(self.launch_prefix[0].strip())

    def __post_init__(self) -> None:
        if is_billing_variable(self.fire_token_env):
            raise ValueError(
                f"cloud.fire_token_env must not be {self.fire_token_env.strip()}: "
                "that variable is removed so cloud sessions bill the subscription"
            )
        for key in self.worker_env:
            if is_billing_variable(key):
                raise ValueError(
                    f"cloud.worker_env must not set {key.strip()}: "
                    "that variable is removed so cloud sessions bill the subscription"
                )
