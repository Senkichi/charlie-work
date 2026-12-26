from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import layout
from ..instrumentation import log_event
from .circuit_breaker import CircuitBreakerState, GhFailureClass, classify_gh_failure

if TYPE_CHECKING:
    from ..config import RuntimeConfig

_DEFAULT_GH_CIRCUIT_BREAKER_FAILURE_THRESHOLD = 5
_DEFAULT_GH_CIRCUIT_BREAKER_COOLDOWN_SECONDS = 60.0


def build_circuit_breaker_state(runtime: "RuntimeConfig | None") -> CircuitBreakerState:
    if runtime is not None:
        breaker_config = runtime.gh_circuit_breaker
        return CircuitBreakerState(
            failure_threshold=breaker_config.failure_threshold,
            cooldown_seconds=breaker_config.cooldown_seconds,
        )
    return CircuitBreakerState(
        failure_threshold=_DEFAULT_GH_CIRCUIT_BREAKER_FAILURE_THRESHOLD,
        cooldown_seconds=_DEFAULT_GH_CIRCUIT_BREAKER_COOLDOWN_SECONDS,
    )


def circuit_breaker_state_path(runtime: "RuntimeConfig | None", repo_root: Path) -> Path:
    state_dir = runtime.state_dir if runtime is not None else layout.DEFAULT_STATE_DIR
    root = Path(state_dir)
    if not root.is_absolute():
        root = repo_root / root
    return layout.state_file_path(root.resolve())


def circuit_breaker_open_message(breaker: CircuitBreakerState, command: list[str]) -> str:
    return (
        f"GitHub circuit breaker open: refusing to run {' '.join(command)} "
        f"after {breaker.consecutive_failures} consecutive transport-class "
        f"gh failure(s) (threshold {breaker.failure_threshold}); cooldown "
        f"{breaker.cooldown_seconds:g}s"
    )


def note_circuit_breaker_result(
    breaker: CircuitBreakerState,
    state_path: Path,
    *,
    error: str | None = None,
    timed_out: bool = False,
) -> None:
    payload: dict[str, Any]
    if classify_gh_failure(error, timed_out=timed_out) is GhFailureClass.TRANSPORT:
        transition = breaker.record_transport_failure()
        if transition == "opened":
            payload = {
                "consecutive_failures": breaker.consecutive_failures,
                "failure_threshold": breaker.failure_threshold,
                "cooldown_seconds": breaker.cooldown_seconds,
            }
            # write-gate-exempt(issue=1833): GitHub client layer has no WriteGate; breaker state is lock-free
            log_event(state_path, "github_circuit_opened", payload)
    else:
        transition = breaker.record_success()
        if transition == "closed":
            payload = {"cooldown_seconds": breaker.cooldown_seconds}
            # write-gate-exempt(issue=1833): GitHub client layer has no WriteGate; breaker state is lock-free
            log_event(state_path, "github_circuit_closed", payload)
