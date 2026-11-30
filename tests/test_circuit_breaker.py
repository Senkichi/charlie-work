"""Unit tests for ``github_capabilities.circuit_breaker`` (issue #1833).

Pure, I/O-free state machine and classifier -- see that module's docstring
for why it is deliberately decoupled from config/instrumentation. Covers the
four acceptance-criteria behaviors directly: classification, trip, half-open,
reset. GitHub.run()'s wiring (fast-fail without spawning gh, event emission)
is covered separately in tests/test_github_circuit_breaker.py.
"""

from __future__ import annotations

import pytest

from charlie_work.github_capabilities.circuit_breaker import (
    CircuitBreakerState,
    GhFailureClass,
    classify_gh_failure,
)
from charlie_work.host.fakes import FakeClock


# --- classify_gh_failure -----------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        # Issue #3263 ci-fleet dedupe: the report scored the twelve other
        # rows "equal" to [connectex] because every row runs the identical
        # path (falsy check -> _TRANSPORT_CLASS_RE.search -> TRANSPORT), so
        # line coverage cannot tell them apart. Coverage-equal is not
        # assertion-equal: each row pins exactly one alternative of the
        # 13-marker alternation TRANSPORT_CLASS_MARKERS compiles into
        # _TRANSPORT_CLASS_RE, and a dropped row leaves that marker
        # unasserted. Each row is kept with a comment naming the marker it
        # asserts that the connectex leaf does not. Removing a leaf id
        # would fail the collect-only gate (#1538), whose only waiver is
        # the operator-applied collect-gate-exempt label.
        # "tls handshake timeout" (Go net/http; the #1832 signature).
        'Post "https://api.github.com/graphql": net/http: TLS handshake timeout',
        # "connection refused" (Go dial).
        "dial tcp: connection refused",
        # "connection reset" (Go read).
        "read: connection reset by peer",
        # "connection was reset" -- the curl (56) spelling; the "connection
        # reset" marker does not substring-match this string.
        "curl: (56) Recv failure: Connection was reset",
        # "could not connect".
        "gh: could not connect to server",
        # "couldn't connect" -- the apostrophe spelling; the "could not
        # connect" marker does not substring-match this string.
        "couldn't connect to host",
        # "error connecting to".
        "Error connecting to api.github.com",
        # "i/o timeout".
        "i/o timeout",
        # "remote end hung up".
        "remote end hung up unexpectedly",
        # "empty reply from server" (curl (52)).
        "empty reply from server",
        # "no such host" (Go net.DNSError).
        "dial tcp: lookup api.github.com: no such host",
        # "could not resolve host" (curl/gh DNS spelling).
        "gh: Could not resolve host: api.github.com",
        # kept leaf: "connectex" (Winsock connect error).
        "connectex: A connection attempt failed",
    ],
    ids=[
        "tls_handshake_timeout",
        "connection_refused",
        "connection_reset",
        "connection_was_reset",
        "could_not_connect",
        "couldnt_connect",
        "error_connecting_to",
        "io_timeout",
        "remote_end_hung_up",
        "empty_reply",
        "no_such_host",
        "could_not_resolve_host",
        "connectex",
    ],
)
def test_classify_gh_failure_detects_transport_markers(error: str) -> None:
    assert classify_gh_failure(error) is GhFailureClass.TRANSPORT


def test_classify_gh_failure_is_case_insensitive() -> None:
    assert classify_gh_failure("TLS Handshake Timeout") is GhFailureClass.TRANSPORT
    assert classify_gh_failure("CONNECTION REFUSED") is GhFailureClass.TRANSPORT


@pytest.mark.parametrize(
    "error",
    [
        # Issue #3263 ci-fleet dedupe: the report scored the five other
        # non-falsy rows "equal" to [bad_credentials] because each runs the
        # identical path (_TRANSPORT_CLASS_RE.search misses every marker ->
        # SEMANTIC); line coverage cannot see which input made the search
        # miss. Coverage-equal is not assertion-equal: each row pins a
        # distinct semantic failure shape against marker drift -- a future
        # marker that matched one of these strings is caught only by its
        # row. The none/empty_string rows were not scored equal: they
        # return at the falsy-`error` early return without reaching the
        # regex, a genuinely different footprint. Removing a leaf id would
        # fail the collect-only gate (#1538), whose only waiver is the
        # operator-applied collect-gate-exempt label.
        "Bad credentials",  # kept leaf: an auth rejection
        # 404 "could not resolve to a X" -- the near-miss row: it contains
        # "could not resolve" but NOT "could not resolve host", pinning
        # that the DNS marker must keep its "host" qualifier.
        "Could not resolve to a Issue with the number 999.",
        "HTTP 422: Validation Failed",  # a 4xx semantic rejection
        # HTTP 5xx/429 rows: transient_errors treats these as retryable
        # precisely because a response reached the caller -- the same fact
        # that means they must never be transport-class for the breaker.
        "HTTP 502: Bad Gateway",
        "HTTP 429: rate limit exceeded",
        "Unknown JSON field",  # a GraphQL-level semantic error
        None,  # falsy early return (never reaches the regex)
        "",  # falsy early return (never reaches the regex)
    ],
    ids=[
        "bad_credentials",
        "not_found",
        "validation_422",
        "gateway_502",
        "rate_limit_429",
        "unknown_field",
        "none",
        "empty_string",
    ],
)
def test_classify_gh_failure_treats_semantic_and_empty_as_semantic(error: str | None) -> None:
    assert classify_gh_failure(error) is GhFailureClass.SEMANTIC


def test_classify_gh_failure_timed_out_is_always_transport_regardless_of_text() -> None:
    # A hang produces no usable stderr; timed_out=True must win regardless of
    # whatever text (or lack of it) accompanies it.
    assert classify_gh_failure(None, timed_out=True) is GhFailureClass.TRANSPORT
    assert (
        classify_gh_failure("HTTP 422: Validation Failed", timed_out=True)
        is GhFailureClass.TRANSPORT
    )


# --- CircuitBreakerState construction ----------------------------------------


def test_constructor_rejects_invalid_failure_threshold() -> None:
    with pytest.raises(ValueError, match="failure_threshold"):
        CircuitBreakerState(failure_threshold=0, cooldown_seconds=1.0)


def test_constructor_rejects_negative_cooldown() -> None:
    with pytest.raises(ValueError, match="cooldown_seconds"):
        CircuitBreakerState(failure_threshold=1, cooldown_seconds=-1.0)


def test_starts_closed_and_allows_calls() -> None:
    breaker = CircuitBreakerState(failure_threshold=3, cooldown_seconds=60.0)
    assert breaker.phase == "closed"
    assert breaker.allow_call() is True
    assert breaker.consecutive_failures == 0


# --- trip ---------------------------------------------------------------------


def test_trips_after_exactly_failure_threshold_consecutive_failures() -> None:
    breaker = CircuitBreakerState(failure_threshold=3, cooldown_seconds=60.0)

    assert breaker.record_transport_failure() is None
    assert breaker.phase == "closed"
    assert breaker.record_transport_failure() is None
    assert breaker.phase == "closed"
    assert breaker.record_transport_failure() == "opened"
    assert breaker.phase == "open"
    assert breaker.consecutive_failures == 3


def test_non_transport_outcome_resets_the_consecutive_streak() -> None:
    breaker = CircuitBreakerState(failure_threshold=3, cooldown_seconds=60.0)

    breaker.record_transport_failure()
    breaker.record_transport_failure()
    assert breaker.consecutive_failures == 2

    assert breaker.record_success() is None  # not tripped -> no transition
    assert breaker.phase == "closed"
    assert breaker.consecutive_failures == 0

    # A fresh run of failures still needs the full threshold again.
    breaker.record_transport_failure()
    breaker.record_transport_failure()
    assert breaker.phase == "closed"


# --- fast-fail while open ------------------------------------------------------


def test_open_breaker_refuses_calls_until_cooldown_elapses() -> None:
    clock = FakeClock(mono=100.0)
    breaker = CircuitBreakerState(
        failure_threshold=1, cooldown_seconds=30.0, clock=clock.monotonic
    )

    breaker.record_transport_failure()
    assert breaker.phase == "open"
    assert breaker.allow_call() is False

    clock.advance(29.9)
    assert breaker.allow_call() is False
    assert breaker.phase == "open"

    clock.advance(0.2)  # total elapsed now >= 30.0
    assert breaker.allow_call() is True
    assert breaker.phase == "half_open"


# --- half-open probe ------------------------------------------------------------


def test_half_open_probe_success_closes_the_breaker() -> None:
    clock = FakeClock()
    breaker = CircuitBreakerState(
        failure_threshold=1, cooldown_seconds=10.0, clock=clock.monotonic
    )

    breaker.record_transport_failure()
    clock.advance(10.0)
    assert breaker.allow_call() is True
    assert breaker.phase == "half_open"

    assert breaker.record_success() == "closed"
    assert breaker.phase == "closed"
    assert breaker.consecutive_failures == 0


def test_half_open_probe_failure_reopens_and_restarts_cooldown() -> None:
    clock = FakeClock()
    breaker = CircuitBreakerState(
        failure_threshold=1, cooldown_seconds=10.0, clock=clock.monotonic
    )

    breaker.record_transport_failure()
    clock.advance(10.0)
    assert breaker.allow_call() is True  # -> half_open

    assert breaker.record_transport_failure() == "opened"
    assert breaker.phase == "open"

    # Cooldown restarted from the failed probe's time, not the original trip.
    assert breaker.allow_call() is False
    clock.advance(9.9)
    assert breaker.allow_call() is False
    clock.advance(0.2)
    assert breaker.allow_call() is True


# --- reset (per-pass rearm) ------------------------------------------------------


def test_reset_rearms_a_tripped_breaker_to_closed() -> None:
    breaker = CircuitBreakerState(failure_threshold=1, cooldown_seconds=60.0)

    breaker.record_transport_failure()
    assert breaker.phase == "open"

    breaker.reset()

    assert breaker.phase == "closed"
    assert breaker.consecutive_failures == 0
    assert breaker.allow_call() is True
