from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from .config_validation import BoolTolerant, Typed

FLEET_SUPERVISOR_SECTION = "fleet_supervisor"


@dataclass(frozen=True)
class FleetSupervisorConfig:
    max_pass_runtime_seconds: Annotated[int, Typed, BoolTolerant] = 1800
    self_deploy_failure_alarm: Annotated[int, Typed, BoolTolerant] = 3
    self_deploy_pull_ci_fleet: Annotated[bool, Typed] = False
    zero_pass_alarm: Annotated[int, Typed, BoolTolerant] = 3
    wedge_kill_loop_alarm: Annotated[int, Typed, BoolTolerant] = 3
    dependency_sync_starvation_seconds: Annotated[int, Typed, BoolTolerant] = 14400
    fleet_lane_concurrency: Annotated[int, Typed, BoolTolerant] = 8
    reap_sweep_interval_seconds: Annotated[int, Typed, BoolTolerant] = 300
