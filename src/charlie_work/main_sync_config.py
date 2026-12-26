from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from .config_validation import NotNull, Positive, Typed


@dataclass(frozen=True)
class MainSyncConfig:
    enabled: Annotated[bool, Typed] = True
    post_sync_command: Annotated[tuple[str, ...], Typed, NotNull] = ()
    post_sync_when_paths: Annotated[tuple[str, ...], Typed, NotNull] = ()
    post_sync_timeout_seconds: Annotated[int, Typed, Positive] = 300
