from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any


class PassDeadlineExceeded(BaseException): ...


def pass_deadline_refusal(command: list[str]) -> PassDeadlineExceeded:
    return PassDeadlineExceeded(f"in-pass deadline exceeded; gh call refused: {' '.join(command)}")


def raise_if_pass_deadline_spent(exceeded: Callable[[], bool] | None, command: list[str]) -> None:
    if exceeded is not None and exceeded():
        raise pass_deadline_refusal(command)


def set_pass_deadline_exceeded(gh: Any, check: Callable[[], bool] | None) -> None:
    object.__setattr__(gh, "_pass_deadline_exceeded", check)


def pass_deadline_spent(gh: Any) -> bool:
    check = getattr(gh, "_pass_deadline_exceeded", None)
    return bool(check is not None and check())


@contextmanager
def pass_deadline_suspended(gh: Any) -> Iterator[None]:
    check = getattr(gh, "_pass_deadline_exceeded", None)
    if check is None:
        yield
        return
    object.__setattr__(gh, "_pass_deadline_exceeded", None)
    try:
        yield
    finally:
        object.__setattr__(gh, "_pass_deadline_exceeded", check)


class PassDeadline:
    def __init__(
        self,
        exceeded: Callable[[], bool] | None,
        result_type: Callable[[bool, str, dict[str, Any]], Any],
        *,
        budget_gate: Callable[[str], bool] | None = None,
    ) -> None:
        self._exceeded = exceeded
        self._result_type = result_type
        self._budget_gate = budget_gate
        self._hit = False
        self.now()

    @property
    def hit(self) -> bool:
        return self._hit

    def now(self) -> bool:
        if not self._hit and self._exceeded is not None:
            self._hit = bool(self._exceeded())
        return self._hit

    def trip(self) -> None:
        self._hit = True

    def skipped(self, name: str) -> Any:
        return self._result_type(
            True,
            f"{name} skipped: in-pass deadline reached",
            {"deadline_deferred": True},
        )

    def phase(self, name: str, fn: Callable[[], Any]) -> Any:
        if self.now():
            return self.skipped(name)
        try:
            if self._budget_gate is not None and self._budget_gate(name):
                return self._result_type(
                    True,
                    f"{name} deferred: GitHub budget below reserve",
                    {"budget_deferred": True},
                )
            return fn()
        except PassDeadlineExceeded:
            self.trip()
            return self.skipped(name)

    def call(self, fn: Callable[[], Any], fallback: Any, *, lane: str | None = None) -> Any:
        if self.now():
            return fallback
        try:
            if lane is not None and self._budget_gate is not None and self._budget_gate(lane):
                return fallback
            return fn()
        except PassDeadlineExceeded:
            self.trip()
            return fallback

    def preflight(self, message: str) -> Any | None:
        if self.now():
            return self._result_type(True, message, {"deadline_deferred": True})
        return None

    def finalize_pass(self, data: dict[str, Any]) -> dict[str, Any] | None:
        if not self.now():
            return None
        data["deadline_deferred"] = True
        return {
            "reviews_completed": len(data.get("reviews", [])),
            "merges_completed": len(data.get("merges", [])),
            "open_tracked_prs": data.get("open_tracked_prs", 0),
        }


def run_deadline_guarded_maintenance(
    deadline: PassDeadline,
    app: Any,
    *,
    now: Any = None,
) -> list[dict[str, Any]]:
    import charlie_work.workflow as _wf
    from charlie_work.aggregate_job_heal import heal_best_effort
    from charlie_work.test_slots import drain_wait_timeouts, slot_dir

    sessions_dir = app._layout.sessions_dir
    reaped = deadline.call(
        lambda: _wf._classify_dead_sessions_and_update_throttle_state(
            sessions_dir,
            app.paths.state_file,
            app.gh,
            app.config,
            write_gate=app.write_gate,
            persist_inconclusive_probe_counter=False,
            now=now,
            fleet_dir_override=app.fleet_dir_override,
        ),
        [],
    )

    if app.config.test_slots.enabled and not app.dry_run:
        drain_wait_timeouts(
            slot_dir(),
            lambda payload: app.write_gate.log_event(
                kind="test_slot_wait_timeout", payload=payload
            ),
        )

    deadline.call(lambda: app._maybe_probe_quota_recovery(now=now), None, lane="quota_probe")

    deadline.call(lambda: app._maybe_reconcile_drift(now=now), None)

    deadline.call(lambda: app._maybe_reclaim_superseded_main_ci(), None, lane="ci_reclaim")

    deadline.call(lambda: heal_best_effort(app, now=now), None)

    deadline.call(
        lambda: app._maybe_post_merge_attribution(now=now),
        None,
        lane="post_merge_attribution",
    )

    deadline.call(
        lambda: app._maybe_strip_cloud_session_footers(),
        None,
        lane="cloud_session_footer",
    )

    deadline.call(lambda: app._maybe_deescalate_mechanical(), None, lane="deescalate")

    _wf._sweep_orphan_processes_for_dead_sessions(
        sessions_dir, app.paths.state_file, app.config, write_gate=app.write_gate
    )

    deadline.call(
        lambda: _wf._detect_and_handle_orphaned_workers(
            sessions_dir,
            app.paths.state_file,
            app.config,
            app.gh,
            write_gate=app.write_gate,
            review_callback=app.review,
            record_review_callback=app.record_review,
            enrich_checks_callback=app._enrich_checks_infra_blocked,
            fleet_dir_override=app.fleet_dir_override,
        ),
        None,
    )
    return reaped
