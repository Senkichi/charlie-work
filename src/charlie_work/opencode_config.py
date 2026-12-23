from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated

from .config_validation import CommandTemplate, Coerced, Typed


@dataclass(frozen=True)
class OpenCodeConfig:
    command: Annotated[
        tuple[str, ...], CommandTemplate({"prompt_path", "issue_number", "branch"})
    ] = ()
    provider: Annotated[str, Typed] = "opencode-go"
    variant: Annotated[str, Typed] = ""
    release_blocked_tool: Annotated[bool, Typed] = True
    venv_source: str | None = None
    worker_env: Annotated[dict[str, str], Coerced] = field(default_factory=dict)
