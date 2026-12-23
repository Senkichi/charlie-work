from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from ..config_validation import AtLeastOne, InRange, NonEmpty, Typed

DASHBOARD_SECTION = "dashboard"


@dataclass(frozen=True)
class DashboardConfig:
    enabled: Annotated[bool, Typed] = True
    host: Annotated[str, Typed, NonEmpty] = "127.0.0.1"
    port: Annotated[int, Typed, InRange(1, 65535)] = 8765
    poll_interval_seconds: Annotated[int, Typed, AtLeastOne] = 20
    collector_interval_seconds: Annotated[int, Typed, AtLeastOne] = 30
    rollup_interval_seconds: Annotated[int, Typed, AtLeastOne] = 120
