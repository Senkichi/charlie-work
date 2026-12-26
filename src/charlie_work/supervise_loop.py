from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

EXIT_RESTART_REQUESTED = 3

PREFLIGHT_REFUSAL_EXIT_CODE = 4

EXIT_FLEET_PAUSED = 5

DEFAULT_MAX_RELAUNCHES = 10

SUSTAINED_RUN_SECONDS = 60.0

CAP_CAUSE_NON_CONVERGENCE = "non_convergence"
CAP_CAUSE_RETIREMENT = "retirement"


@dataclass(frozen=True)
class SuperviseLoopResult:
    launches: int
    relaunches: int
    last_exit_code: int
    cap_reached: bool
    cap_cause: str | None = None
    stop_requested: bool = False


def run_supervise_relaunch_loop(
    spawn: Callable[[int], int],
    *,
    max_relaunches: int = DEFAULT_MAX_RELAUNCHES,
    log: Callable[[str], None] = print,
    on_cap_reached: Callable[[SuperviseLoopResult], None] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sustained_run_seconds: float = SUSTAINED_RUN_SECONDS,
    stop_requested: Callable[[], bool] | None = None,
) -> SuperviseLoopResult:
    if max_relaunches < 0:
        raise ValueError(f"max_relaunches must be >= 0, got {max_relaunches}")

    launches = 0
    relaunches = 0
    consecutive_fast = 0
    while True:
        launches += 1
        started_at = monotonic()
        exit_code = spawn(launches)
        child_ran_for = monotonic() - started_at
        if exit_code != EXIT_RESTART_REQUESTED:
            return SuperviseLoopResult(
                launches=launches,
                relaunches=relaunches,
                last_exit_code=exit_code,
                cap_reached=False,
            )

        if stop_requested is not None and stop_requested():
            log("supervise-loop: operator stop request pending; not relaunching")
            return SuperviseLoopResult(
                launches=launches,
                relaunches=relaunches,
                last_exit_code=exit_code,
                cap_reached=False,
                stop_requested=True,
            )

        sustained = child_ran_for >= sustained_run_seconds
        consecutive_fast = 0 if sustained else consecutive_fast + 1

        if relaunches >= max_relaunches:
            non_converging = consecutive_fast == launches
            result = SuperviseLoopResult(
                launches=launches,
                relaunches=relaunches,
                last_exit_code=exit_code,
                cap_reached=True,
                cap_cause=(CAP_CAUSE_NON_CONVERGENCE if non_converging else CAP_CAUSE_RETIREMENT),
            )
            if non_converging:
                log(
                    f"supervise-loop: relaunch cap reached ({relaunches}/{max_relaunches}) "
                    f"after {launches} launch(es); every child exited within "
                    f"{sustained_run_seconds:.0f}s without completing work. Exiting so "
                    f"the scheduled task's next tick relaunches on current code -- "
                    f"this means self-deploy is not converging."
                )
            else:
                log(
                    f"supervise-loop: relaunch cap reached ({relaunches}/{max_relaunches}) "
                    f"after {launches} launch(es), with children running normally in "
                    f"between. Retiring this wrapper so the scheduled task's next tick "
                    f"starts one on current code -- expected after sustained uptime, "
                    f"not a self-deploy fault."
                )
            if on_cap_reached is not None:
                on_cap_reached(result)
            return result

        relaunches += 1
        log(
            f"supervise-loop: supervisor requested restart (exit "
            f"{EXIT_RESTART_REQUESTED}); relaunching immediately "
            f"({relaunches}/{max_relaunches})"
        )
