"""Devin-shell failure-classification policy.

The failure classifier itself is ``worker_fate.classify_for`` (design doc §7;
the per-adapter ``_classify_session_failure`` copies are deleted). What lives
here is the devin-adapter-specific policy around it:

* ``get_rate_limit_defer_until`` — the rate-limit deferral window derivation.
  It is not part of the ``classify_failure`` merge, but shares its
  emission-anchor helper, imported lazily from ``worker_fate`` to avoid a
  cycle.
* ``update_session_record_with_failure_classification`` — the devin-facing
  delegate to ``sidecar_failure.record_sidecar_failure``. The shared writer
  owns classification, while this adapter module keeps the import path and
  signature existing callers use.

``devin_shell`` re-exports both so existing callers keep resolving through
``charlie_work.devin_shell``.

Signature matching itself is NOT here — the substring/"resets in N minutes"
extraction lives in ``throttle_signatures`` (the single point of enforcement
shared with the claude-code sibling adapter); this module consumes it and
owns the devin-adapter-specific cooldown policy around it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import OrchestratorConfig
from .throttle_signatures import match_throttle_tail

# Provider throttle signatures — matched against session log tails to classify
# failure kinds. The defaults are sourced from RuntimeConfig so there is a single
# default list; callers can override via config for new provider phrasings.
# Matching itself (substring + "resets in N minutes" extraction) is unified in
# throttle_signatures.match_throttle_tail — used by get_rate_limit_defer_until
# below (PR #262 review findings F1/F5).
_DEFAULT_THROTTLE_ERROR_MARKERS = OrchestratorConfig().runtime.throttle_error_markers

# Default cooldown duration when we can't parse a specific reset time
_DEFAULT_RATE_LIMIT_COOLDOWN_MINUTES = 15


def get_rate_limit_defer_until(
    log_path: Path,
    slack_minutes: int,
    now: datetime | None = None,
    throttle_error_markers: Sequence[str] | None = None,
    resume_margin_seconds: int = 0,
    log_digest: Callable[[str], str] | None = None,
) -> str | None:
    """Return a defer-until ISO timestamp for a log tail containing a rate-limit signature.

    Reads the same 2KB tail as ``worker_fate.classify_for`` and matches
    against the same config-driven markers via ``throttle_signatures.
    match_throttle_tail`` (issue #247; unified with the classifier per PR
    #262 review findings F1/F5 — previously each function
    carried its own copy of this matching logic). If the tail matches and a
    ``"resets in N minutes"`` value is found, the defer deadline is anchored
    at the message's emission time (issue #1997, shared with
    ``worker_fate.classify_failure`` via ``_throttle_emission_anchor``):
    ``emitted_at + N minutes + slack + resume_margin_seconds``. Otherwise the
    fallback ``_DEFAULT_RATE_LIMIT_COOLDOWN_MINUTES`` is used. A computed
    deadline already in the past is clamped to ``now`` — a zero-length
    window that ``_is_deferred`` treats as already expired.

    ``throttle_error_markers`` defaults to ``RuntimeConfig``'s default list
    when not provided (backward compatible with pre-#260 callers).

    ``resume_margin_seconds`` is an extra safety margin past the provider's
    reported reset time. Provider reset estimates are floors, not guarantees,
    and dispatching at T+0 races the actual reset (issue #499).

    Returns None when the log is missing, unreadable, or does not contain a
    rate-limit signature. Quota exhaustion is intentionally not deferred here.
    """
    if now is None:
        now = datetime.now(UTC)

    if not log_path.exists():
        return None

    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if log_digest is not None:
        # Same narrowing classify_failure applies (AdapterFateProfile.log_digest).
        log_text = log_digest(log_text)

    tail = log_text[-2048:] if len(log_text) > 2048 else log_text

    markers = (
        throttle_error_markers
        if throttle_error_markers is not None
        else _DEFAULT_THROTTLE_ERROR_MARKERS
    )
    matched, reset_minutes = match_throttle_tail(tail, markers)
    if not matched:
        return None

    minutes = reset_minutes if reset_minutes is not None else _DEFAULT_RATE_LIMIT_COOLDOWN_MINUTES
    cooldown = timedelta(minutes=minutes + slack_minutes, seconds=resume_margin_seconds)
    if reset_minutes is None:
        # No stated countdown: the default cooldown is a synthetic
        # post-detection window, not a countdown that started at emission.
        defer_until = now + cooldown
    else:
        # Issue #1997: same emission-time anchor as worker_fate.classify_for —
        # the provider's countdown started when the log line was written, not
        # now. max(now, ...) keeps a born-expired window a zero-length deferral
        # rather than a negative one. Lazy import: the anchor helper now lives
        # in worker_fate (design doc §7), and a top-level import here would
        # cycle (worker_fate -> worker -> claude_code/devin_shell already
        # imports this module's sibling functions).
        from .failure_classifier import _throttle_emission_anchor

        emitted_at = _throttle_emission_anchor(log_path, tail, now=now, throttle_markers=markers)
        defer_until = max(now, emitted_at + cooldown)
    return defer_until.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def update_session_record_with_failure_classification(
    sessions_dir: Path,
    issue_number: int,
    *,
    fallback_kind: str | None = None,
    config: OrchestratorConfig | None = None,
    session_completed: bool = False,
    now: datetime | None = None,
) -> tuple[str | None, str | None]:
    """Update a devin session record through the shared Sidecar failure writer."""
    from . import sidecar_failure

    return sidecar_failure.record_sidecar_failure(
        "devin",
        sessions_dir,
        issue_number,
        fallback_kind=fallback_kind,
        config=config,
        session_completed=session_completed,
        now=now,
    )
