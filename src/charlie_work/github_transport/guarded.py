from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from ..api_budget import (
    GitHubRateBudget,
    GitHubRateWindow,
    GitHubSample,
    GitHubSpend,
    GitHubUsedCursor,
    advance_used_cursor,
    github_headroom,
    observe_github_rate,
    record_github_spend,
    sample_github_rate,
)
from ..instrumentation import log_event
from ..pass_deadline import raise_if_pass_deadline_spent
from ..transient_errors import is_transient_network_error
from .capability import resolve_capability
from .failure_markers import is_pre_connection_text, is_transport_class_text
from .gh_adapter import render_argv
from .outcome import FailureKind, Outcome, Response, TransportFailure, render_legacy_error
from .request import CliCommand, CliRequest, Request, RestRequest
from .shared_budget import (
    DEFAULT_TOKEN_KEY,
    SharedBudgetFile,
    merge_github_rate,
    token_fingerprint,
)
from .token_hygiene import is_well_formed, redact

logger = logging.getLogger(__name__)

_JITTER_FRACTION = 0.25

_DEFAULT_MAX_RETRIES = 3
_DEFAULT_RETRY_BASE_SECONDS = 1.0
_DEFAULT_TIMEOUT_SECONDS = 30.0
_DEFAULT_LONG_CALL_TIMEOUT_SECONDS = 120.0
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})
_DEFAULT_PRIMARY_LIMIT_MAX_WAIT_SECONDS = 30.0
_PRIMARY_LIMIT_RESET_MARGIN_SECONDS = 1.0
_DETAIL_LIMIT = 300

FALLBACK_KINDS = frozenset(
    {FailureKind.TOKEN_UNAVAILABLE, FailureKind.ADAPTER_DEFECT, FailureKind.CONNECT}
)
_BREAKER_KINDS = frozenset(
    {
        FailureKind.CONNECT,
        FailureKind.SENT_NO_RESPONSE,
        FailureKind.TIMEOUT,
        FailureKind.CLI_MISSING,
    }
)


class Adapter(Protocol):
    name: str

    def send(self, request: Request, *, token: str | None, timeout: float) -> Outcome: ...


class GitHubTransport(Protocol):
    def send(self, request: Request) -> Outcome: ...


class RuntimePort(Protocol):
    @property
    def gh_transport(self) -> str: ...
    @property
    def gh_max_retries(self) -> int: ...
    @property
    def gh_retry_base_seconds(self) -> float: ...
    @property
    def gh_timeout_seconds(self) -> float: ...
    @property
    def gh_long_call_timeout_seconds(self) -> float: ...


class BreakerPort(Protocol):
    @property
    def consecutive_failures(self) -> int: ...
    @property
    def failure_threshold(self) -> int: ...
    @property
    def cooldown_seconds(self) -> float: ...
    def allow_call(self) -> bool: ...
    def record_success(self) -> str | None: ...
    def record_transport_failure(self) -> str | None: ...


@dataclass(frozen=True)
class Adapters:
    http: Adapter
    gh: Adapter


class UsedCursor:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value = GitHubUsedCursor()
        self._exhausted: set[tuple[str, int]] = set()

    def first_exhaustion(self, resource: str, reset_epoch: int | None, now: float) -> bool:
        window = reset_epoch if reset_epoch is not None else -(int(now) // 3600) - 1
        key = (resource, window)
        with self._lock:
            if key in self._exhausted:
                return False
            self._exhausted.add(key)
            return True

    def advance(self, sample: GitHubSample) -> int:
        with self._lock:
            self._value, points = advance_used_cursor(self._value, sample)
            return points


PROCESS_USED_CURSOR = UsedCursor()


class RateBudgetHolder:
    def __init__(
        self, cursor: UsedCursor | None = None, shared: SharedBudgetFile | None = None
    ) -> None:
        self._lock = threading.Lock()
        self._value = GitHubRateBudget()
        self._spend = GitHubSpend()
        self._cursor = cursor if cursor is not None else PROCESS_USED_CURSOR
        self._shared = shared
        self._token_key = DEFAULT_TOKEN_KEY

    @property
    def value(self) -> GitHubRateBudget:
        with self._lock:
            local, shared, key = self._value, self._shared, self._token_key
        return local if shared is None else merge_github_rate(local, shared.read(key))

    @property
    def shared_enabled(self) -> bool:
        return self._shared is not None

    def bind_token(self, token: str | None) -> None:
        with self._lock:
            self._token_key = token_fingerprint(token)

    @property
    def spend(self) -> GitHubSpend:
        with self._lock:
            return self._spend

    def observe(self, response: Response, now: float, capability: str = "unattributed") -> None:
        sample = sample_github_rate(response.headers)
        points = self._cursor.advance(sample)
        with self._lock:
            self._value = observe_github_rate(self._value, response.headers, now)
            self._spend = record_github_spend(
                self._spend,
                capability,
                sample.resource,
                points=points,
                metered=sample.used is not None and sample.reset_epoch is not None,
            )
            local, shared, key = self._value, self._shared, self._token_key
        if shared is not None:
            shared.publish(key, local)

    def take_spend(self) -> GitHubSpend:
        with self._lock:
            spend, self._spend = self._spend, GitHubSpend()
            return spend

    def first_exhaustion(self, resource: str, reset_epoch: int | None, now: float) -> bool:
        return self._cursor.first_exhaustion(resource, reset_epoch, now)


def circuit_open_message(breaker: BreakerPort, description: str) -> str:
    return (
        f"GitHub circuit breaker open: refusing to run {description} "
        f"after {breaker.consecutive_failures} consecutive transport-class "
        f"gh failure(s) (threshold {breaker.failure_threshold}); cooldown "
        f"{breaker.cooldown_seconds:g}s"
    )


def _is_rate_limited(response: Response) -> bool:
    if response.status == 429:
        return True
    if response.status == 403 and response.header("x-ratelimit-remaining") == "0":
        return True
    return any(error.type == "RATE_LIMITED" for error in response.graphql_errors)


def _is_primary_rate_limited(response: Response) -> bool:
    if response.status in (403, 429) and response.header("x-ratelimit-remaining") == "0":
        return True
    return any(error.type == "RATE_LIMITED" for error in response.graphql_errors)


def is_retryable(outcome: Outcome, *, is_mutation: bool) -> bool:
    if isinstance(outcome, TransportFailure):
        if outcome.kind is FailureKind.CONNECT:
            return True
        if outcome.kind in (FailureKind.SENT_NO_RESPONSE, FailureKind.TIMEOUT):
            return not is_mutation
        return False
    if outcome.status == 0:
        text = render_legacy_error(outcome)
        return response_is_transient(outcome) and (not is_mutation or is_pre_connection_text(text))
    if is_mutation:
        return False
    return response_is_transient(outcome)


def response_is_transient(response: Response) -> bool:
    if response.status == 0:
        return is_transient_network_error(render_legacy_error(response))
    return response.status in _RETRYABLE_STATUSES or _is_rate_limited(response)


def _response_is_transport_class(response: Response) -> bool:
    return response.status == 0 and is_transport_class_text(render_legacy_error(response))


class GuardedTransport:
    def __init__(
        self,
        adapters: Adapters,
        *,
        runtime: RuntimePort | None = None,
        dry_run: bool = False,
        breaker: BreakerPort | None = None,
        state_path: Path | None = None,
        resolve_owner_repo: Callable[[], tuple[str, str]] | None = None,
        pass_deadline_exceeded: Callable[[], bool] | None = None,
        budget: RateBudgetHolder | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[float, float], float] = random.uniform,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._adapters = adapters
        self._runtime = runtime
        self.dry_run = dry_run
        self._breaker = breaker
        self._state_path = state_path
        self._resolve_owner_repo = resolve_owner_repo
        self._exceeded = pass_deadline_exceeded
        self.budget = budget if budget is not None else RateBudgetHolder()
        self._sleep = sleep
        self._jitter = jitter
        self._now = now
        self._token: str | None = None
        self._token_lock = threading.Lock()
        self._token_key_tried = False
        self._breaker_lock = threading.Lock()

    def _kill_switch(self) -> bool:
        return self._runtime is not None and self._runtime.gh_transport == "gh"

    @property
    def kill_switch(self) -> bool:
        return self._kill_switch()

    def _max_retries(self) -> int:
        return self._runtime.gh_max_retries if self._runtime else _DEFAULT_MAX_RETRIES

    def _retry_base(self) -> float:
        rt = self._runtime
        return rt.gh_retry_base_seconds if rt else _DEFAULT_RETRY_BASE_SECONDS

    def _timeout(self, request: Request) -> float:
        long_call = getattr(request, "long_call", False)
        if long_call:
            rt = self._runtime
            return rt.gh_long_call_timeout_seconds if rt else _DEFAULT_LONG_CALL_TIMEOUT_SECONDS
        return self._runtime.gh_timeout_seconds if self._runtime else _DEFAULT_TIMEOUT_SECONDS

    def governor_enabled(self) -> bool:
        return bool(getattr(self._runtime, "github_budget_governor", True))

    def _primary_limit_wait(self, reset: int) -> float | None:
        bound = getattr(
            self._runtime,
            "gh_primary_limit_max_wait_seconds",
            _DEFAULT_PRIMARY_LIMIT_MAX_WAIT_SECONDS,
        )
        delay = max(0.0, reset - self._now()) + _PRIMARY_LIMIT_RESET_MARGIN_SECONDS
        return delay if delay <= bound else None

    def rate_window(self, resource: str) -> GitHubRateWindow | None:
        self._ensure_budget_key()
        return github_headroom(self.budget.value, resource, self._now())

    def _ensure_budget_key(self) -> None:
        if self._token_key_tried or not self.budget.shared_enabled or self._kill_switch():
            return
        self._token_key_tried = True
        self._token_or_resolve()

    def fresh_rate_window(self, resource: str, max_age_seconds: float) -> GitHubRateWindow | None:
        self._ensure_budget_key()
        now = self._now()
        window = github_headroom(self.budget.value, resource, now)
        if window is None or now - window.observed_epoch > max_age_seconds:
            return None
        return window

    def take_spend(self) -> GitHubSpend:
        return self.budget.take_spend()

    def set_pass_deadline_exceeded(self, check: Callable[[], bool] | None) -> None:
        self._exceeded = check

    def reset_circuit_breaker(self) -> None:
        reset = getattr(self._breaker, "reset", None)
        if callable(reset):
            with self._breaker_lock:
                reset()

    def send(self, request: Request) -> Outcome:
        if self.dry_run and request.is_mutation:
            return Response(200, (), "", "dry_run")
        resolved = self._fill_placeholders(request)
        if isinstance(resolved, TransportFailure):
            return resolved
        request = resolved
        command = [request.describe()]
        if self._breaker is not None:
            with self._breaker_lock:
                allowed = self._breaker.allow_call()
            if not allowed:
                detail = circuit_open_message(self._breaker, request.describe())
                return TransportFailure(FailureKind.CIRCUIT_OPEN, detail, "guard")
        max_retries = self._max_retries()
        outcome: Outcome | None = None
        waited_for_reset = False
        for attempt in range(max_retries + 1):
            raise_if_pass_deadline_spent(self._exceeded, command)
            outcome = self._attempt(request)
            if isinstance(outcome, Response) and not isinstance(request, CliRequest):
                capability = resolve_capability(request)
                self.budget.observe(outcome, self._now(), capability)
                primary_limited = _is_primary_rate_limited(outcome)
                if primary_limited:
                    self._emit_rate_limited(request, outcome, capability)
            else:
                primary_limited = False
            if attempt >= max_retries or not is_retryable(
                outcome, is_mutation=request.is_mutation
            ):
                break
            raise_if_pass_deadline_spent(self._exceeded, command)
            reset = (
                sample_github_rate(outcome.headers).reset_epoch
                if primary_limited and isinstance(outcome, Response)
                else None
            )
            if reset is not None and self.governor_enabled():
                wait = None if waited_for_reset else self._primary_limit_wait(reset)
                if wait is None:
                    break
                waited_for_reset = True
                logger.warning(
                    "GitHub primary rate limit on %s; waiting %.0fs for the reset",
                    request.describe(),
                    wait,
                )
                self._sleep(wait)
                continue
            delay = self._retry_base() * (2**attempt)
            wait = max(
                0.0, delay + self._jitter(-_JITTER_FRACTION * delay, _JITTER_FRACTION * delay)
            )
            logger.warning(
                "GitHub %s failed (attempt %d/%d); retrying in %.2fs",
                request.describe(),
                attempt + 1,
                max_retries + 1,
                wait,
            )
            self._sleep(wait)
        assert outcome is not None
        self._note_breaker(outcome)
        return outcome

    def _fill_placeholders(self, request: Request) -> Request | TransportFailure:
        if not isinstance(request, RestRequest) or not request.needs_repo:
            return request
        if self._resolve_owner_repo is None:
            return TransportFailure(
                FailureKind.ADAPTER_DEFECT, "no owner/repo resolver for a templated route", "guard"
            )
        try:
            owner, repo = self._resolve_owner_repo()
            return request.resolve(owner, repo)
        except Exception as exc:  # noqa: BLE001 - resolver failures are values at this seam
            return TransportFailure(
                FailureKind.ADAPTER_DEFECT, f"{type(exc).__name__}: {exc}", "guard"
            )

    def _attempt(self, request: Request) -> Outcome:
        timeout = self._timeout(request)
        if isinstance(request, CliRequest) or self._kill_switch():
            return self._adapters.gh.send(request, token=None, timeout=timeout)
        outcome = self._send_http(request, timeout)
        if isinstance(outcome, TransportFailure) and outcome.kind in FALLBACK_KINDS:
            self._emit_fallback(request, outcome)
            return self._adapters.gh.send(request, token=None, timeout=timeout)
        return outcome

    def _send_http(self, request: Request, timeout: float) -> Outcome:
        token = self._token_or_resolve()
        if token is None:
            return TransportFailure(FailureKind.TOKEN_UNAVAILABLE, "gh auth token failed", "guard")
        outcome = self._adapters.http.send(request, token=token, timeout=timeout)
        if isinstance(outcome, Response) and outcome.status == 401:
            token = self._token_or_resolve(refresh=True)
            if token is None:
                detail = "gh auth token re-resolution failed after HTTP 401"
                return TransportFailure(FailureKind.TOKEN_UNAVAILABLE, detail, "guard")
            outcome = self._adapters.http.send(request, token=token, timeout=timeout)
        return outcome

    def _token_or_resolve(self, *, refresh: bool = False) -> str | None:
        with self._token_lock:
            if refresh:
                self._token = None
            if self._token is not None:
                return self._token
        result = self.send(CliRequest(CliCommand.AUTH_TOKEN))
        token = result.body.strip() if isinstance(result, Response) and result.ok else ""
        if token and not is_well_formed(token):
            logger.warning("gh auth token returned a malformed token; ignoring it")
            token = ""
        with self._token_lock:
            self._token = token or None
            resolved = self._token
        self.budget.bind_token(resolved)
        return resolved

    def _emit_fallback(self, request: Request, failure: TransportFailure) -> None:
        if self._state_path is None:
            return
        payload = {
            "command": " ".join(render_argv(request)[0]),
            "request": request.describe(),
            "reason": failure.kind.value,
            "detail": redact(failure.detail, self._token)[:_DETAIL_LIMIT],
            "mutation": request.is_mutation,
        }
        # write-gate-exempt(issue=1834): GitHub client layer has no WriteGate; transport fallback bookkeeping is lock-free
        log_event(self._state_path, "github_transport_fallback", payload)

    def _emit_rate_limited(self, request: Request, response: Response, capability: str) -> None:
        sample = sample_github_rate(response.headers)
        if not self.budget.first_exhaustion(sample.resource, sample.reset_epoch, self._now()):
            return
        logger.warning(
            "GitHub primary rate limit hit on %s (%s): %s",
            sample.resource,
            capability,
            request.describe(),
        )
        if self._state_path is None:
            return
        payload = {
            "resource": sample.resource,
            "capability": capability,
            "request": request.describe(),
            "status": response.status,
            "limit": sample.limit,
            "remaining": sample.remaining,
            "reset": sample.reset_epoch,
        }
        # write-gate-exempt(issue=2439): GitHub client layer has no WriteGate; rate-limit bookkeeping is lock-free
        log_event(self._state_path, "github_rate_limited", payload)

    def _note_breaker(self, outcome: Outcome) -> None:
        breaker = self._breaker
        if breaker is None:
            return
        counts = (
            outcome.kind in _BREAKER_KINDS
            if isinstance(outcome, TransportFailure)
            else _response_is_transport_class(outcome)
        )
        with self._breaker_lock:
            transition = breaker.record_transport_failure() if counts else breaker.record_success()
            payload = {
                "consecutive_failures": breaker.consecutive_failures,
                "failure_threshold": breaker.failure_threshold,
                "cooldown_seconds": breaker.cooldown_seconds,
            }
        if self._state_path is None:
            return
        if transition == "opened":
            # write-gate-exempt(issue=1833): GitHub client layer has no WriteGate; breaker state is lock-free
            log_event(self._state_path, "github_circuit_opened", payload)
        elif transition == "closed":
            # write-gate-exempt(issue=1833): GitHub client layer has no WriteGate; breaker state is lock-free
            log_event(
                self._state_path,
                "github_circuit_closed",
                {"cooldown_seconds": payload["cooldown_seconds"]},
            )


__all__ = [
    "Adapter",
    "Adapters",
    "BreakerPort",
    "FALLBACK_KINDS",
    "GitHubTransport",
    "GuardedTransport",
    "PROCESS_USED_CURSOR",
    "RateBudgetHolder",
    "RuntimePort",
    "UsedCursor",
    "circuit_open_message",
    "is_retryable",
]
