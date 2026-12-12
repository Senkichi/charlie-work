"""Shared provider-throttle tail-matching helper.

``worker_fate.classify_for`` and
``get_rate_limit_defer_until`` (``devin_shell.py``, issue #247) each answer
the same question — "does this log tail contain a provider-throttle
signature, and if so, when does the cooldown end?" — against the same
config-driven marker list (``RuntimeConfig.throttle_error_markers``).

Before this module existed, each of the three call sites carried its own
copy of the substring-match-plus-"resets in N minutes" logic (PR #262
review findings F1/F5), and the copies drifted: one still referenced a
module-level ``_RATE_LIMIT_PATTERN`` regex that a sibling change had
deleted, a latent ``NameError``. This module is the single point of
enforcement — a new throttle signature only needs a config change
(``RuntimeConfig.throttle_error_markers``), never a source edit in three
places.

Issue #260 (corrected premise): "A tool was rejected by the user" is the
Devin CLI's own surfacing of a PreToolUse hook block, not a provider
throttle condition — it must never reach this matcher via the default
marker list. See ``post_mortem.py`` for the ``worker_blocked`` classifier
that owns that signature instead.

Issue #612: Claude Code's account-level session-limit notice names a
specific clock-time reset in an IANA zone, e.g. "resets 1:20am
(America/Los_Angeles)". ``match_throttle_tail`` only extracts the
"resets in N minutes" form, so this clock-time form was thrown away and
the reviewer-quota backoff fell back to a fixed ``quota_reset_hours``
window — backing off 5h when the limit resets in 30 min, or re-spending
into a still-closed window when it resets in 8h. ``parse_reset_clock_time``
is the single parser for the clock-time form, returning the next UTC
occurrence of the named reset time so callers can back off until the
provider's own stated reset instead of a fixed guess.

Issue #1684: quota-exhaustion classification also lives here
(``match_quota_tail``), keyed primarily on the structured
``cognition.ai/errorKind`` trailer with ``RuntimeConfig.quota_error_markers``
as the prose fallback — one definition shared by both adapters instead of
the two hand-maintained regex copies that drifted on "daily" vs "weekly"
provider wording.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# "resets in N minutes" / "reset in N hours M minutes" — extracts a specific
# provider-reported cooldown duration when present in the log tail. Either
# the hours part or the minutes part may be absent (issue #2042: the Devin
# SWE 2 free-model notice reads "Your limit will reset in 4 hours 8
# minutes."). Both groups are optional, so ``_parse_reset_in_minutes``
# skips matches that captured neither (e.g. "reset in 5 seconds").
_RESETS_IN_PATTERN = re.compile(
    r"resets? in\s+(?:(\d+)\s*(?:hours?|hrs?)\b)?[\s,]*(?:and\s+)?(?:(\d+)\s*(?:minutes?|mins?)\b)?",
    re.IGNORECASE,
)

# "resets H:MMam/pm (IANA zone)" — Claude Code's session-limit notice names
# a specific clock time and the IANA timezone it resets in (observed
# verbatim 2026-07-21: "resets 4:40pm (America/Los_Angeles)"). Captures the
# hour, minute, am/pm, and zone name so ``parse_reset_clock_time`` can
# resolve the next occurrence of that clock time in that zone and convert to
# UTC. ``\s*`` tolerates the "4:40pm" and "4:40 pm" forms.
_RESETS_CLOCK_PATTERN = re.compile(
    r"resets?\s+(\d{1,2}):(\d{2})\s*(am|pm)\s*\(([^)]+)\)",
    re.IGNORECASE,
)

# Structured provider quota discriminator (issue #1684): the Devin CLI's
# quota errors carry a JSON trailer with a stable, structured
# ``cognition.ai/errorKind`` field — observed verbatim 2026-09-17:
#   {"cognition.ai/errorKind": "resource_exhausted",
#    "cognition.ai/retryable": true}
# — which is far more reliable than the English sentence around it (the
# prose said "daily", then "weekly" — a drift that silently defeated the
# previous prose-only pattern and burned the review-attempt cap on PR
# #1595). Anchored to the exact ``resource_exhausted`` value so sibling
# kinds ("internal", "permission_denied", ...) never classify as quota.
_RESOURCE_EXHAUSTED_PATTERN = re.compile(
    r'"cognition\.ai/errorKind"\s*:\s*"resource_exhausted"',
    re.IGNORECASE,
)

# Provider authentication failures (issue #484). N3 (wf-review-opus.md,
# wf-8-review-fixes): this pattern used to be hand-duplicated verbatim in
# both ``claude_code.py`` and ``worker_fate.py`` (the latter's own comment
# said "moved verbatim from claude_code.py"), a byte-for-byte copy that
# could silently drift the way ``_RATE_LIMIT_PATTERN`` once did (see this
# module's docstring). Word-boundary 401/403 so a coincidental numeric
# substring like "issue #4019" cannot trip a false cooldown.
_PROVIDER_AUTH_PATTERN = re.compile(
    r"\b401\b|\b403\b|authentication(?:\s+failed)?|unauthorized|"
    r"invalid[-\s]?api[-\s]?key|invalid[-\s]?authentication|"
    r"permission_denied|auth(?:entication)?\s+error",
    re.IGNORECASE,
)

# Harness-level credential failure (issue #2810): the harness CLI itself could
# not authenticate, so *every* launch on that harness fails the same way no
# matter the issue, repo or model. Distinct from ``provider_auth`` (the api
# harness's per-repo 24h cooldown on a 401/403 in the model call): this kind
# arms no per-repo ``throttled_until`` at all -- ``role_quota_ledger`` records
# a fleet-wide harness block instead, and ``harness_auth_block`` probes it back
# open. It joins ``PROVIDER_THROTTLE_FAILURE_KINDS`` below purely for the cap
# exemption (the death is not the worker's fault).
HARNESS_AUTH_FAILED_KIND = "harness_auth_failed"

# The ``failure_kind`` values that represent a provider-side throttle
# condition — the kinds for which ``worker_fate.classify_for`` arms
# ``throttled_until`` (``harness_auth_failed`` is the one member that arms
# none: its fleet-wide block lives in the quota ledger). Cap accounting uses
# this set so a zero-turn death
# caused by a global provider condition (quota wall, rate limit, dead
# API key) is never charged against the issue's redispatch/rework caps
# (issue #1684): those caps exist to bound retries of *worker* failures,
# and the fleet-wide cooldown is already armed by the classifier.
# ``provider_suspended`` is deliberately absent — it is terminal (no
# cooldown) and escalates deterministically on first occurrence via
# ``DETERMINISTIC_ESCALATION_FAILURE_KINDS``.
# ``cloud_unavailable`` (the cloud watcher could not reach or prepare the cloud
# side) joins them: it arms a cooldown and the death is not the worker's.
# ``role_quota_ledger.RESTRICTING_FAILURE_KINDS`` must stay within this set.
PROVIDER_THROTTLE_FAILURE_KINDS: frozenset[str] = frozenset(
    {
        "quota_exhausted",
        "rate_limited",
        "provider_auth",
        HARNESS_AUTH_FAILED_KIND,
        "cloud_unavailable",
    }
)


def is_provider_throttle_failure(failure_kind: str | None) -> bool:
    """True when ``failure_kind`` is a provider-throttle classification.

    Single point of enforcement for the issue #1684 exemption family: a
    death classified in ``PROVIDER_THROTTLE_FAILURE_KINDS`` is a global
    provider condition, not a worker-quality signal, so it must not
    consume any redispatch cap or timed escalation. Every lane that
    credits a worker death — the rework-restore lane, the pre-review
    rework route, the dead-session no-open-PR relabel lane (all #1684),
    and the dead-dispatched timed reap plus its orphan-redispatch
    bookkeeping (#1917) — calls this same predicate so a new lane cannot
    silently reintroduce the raw membership test and miss a kind.
    ``None`` (unclassifiable death) is never a throttle kind.
    """
    return failure_kind in PROVIDER_THROTTLE_FAILURE_KINDS


def _parse_reset_in_minutes(tail: str) -> int | None:
    """Total minutes of the first "reset(s) in [N hours] [M minutes]" clause."""
    for match in _RESETS_IN_PATTERN.finditer(tail):
        hours, minutes = match.group(1), match.group(2)
        if hours is None and minutes is None:
            continue
        return int(hours or 0) * 60 + int(minutes or 0)
    return None


def is_provider_auth_failure(tail: str) -> bool:
    """True when ``tail`` carries a provider authentication-failure signature.

    Single point of enforcement (N3, wf-review-opus.md): both
    ``claude_code.py``'s quota-probe classifier and ``worker_fate.py``'s
    rule-6 tail classifier call this instead of each matching their own
    compiled copy of ``_PROVIDER_AUTH_PATTERN``.
    """
    return _PROVIDER_AUTH_PATTERN.search(tail) is not None


# devin-shell harness-auth signatures (issue #2810). Each is matched against the
# body of a line that BEGINS ``Error:`` -- the CLI's own error output -- never
# against prose mid-line, so a worker's transcript that merely quotes the
# message (an issue about this very failure) cannot classify. The first two
# were captured verbatim from the operator host's worker logs; the command
# spelling in the "Not logged in" hint varies (``devin`` in worker logs,
# ``devin.exe`` quoted in issue #2784), so the hint is deliberately not part of
# the match. The third is the invalid-key variant that replaces "Not logged in"
# once the on-disk key is rejected server-side.
_DEVIN_NOT_LOGGED_IN = re.compile(r"Not logged in\b", re.IGNORECASE)
_DEVIN_INVALID_API_KEY = re.compile(r"Authentication required:\s*invalid api key\b", re.IGNORECASE)
# "Unknown model: 'x'" is an auth fault ONLY when the model list is empty -- the
# list comes from the same team-settings fetch the invalid key fails. With a
# non-empty list it is a config error (a typo'd model name) and must not match.
_DEVIN_UNKNOWN_MODEL = re.compile(r"Unknown model:\s*'[^'\n]*'\s*$", re.IGNORECASE)
_DEVIN_AVAILABLE_HEADER = re.compile(r"Available:\s*$", re.IGNORECASE)
_HARNESS_AUTH_EVIDENCE_MAX_CHARS = 300


def is_claude_synthetic_auth_assistant(event: Mapping[str, object]) -> bool:
    """True for Claude Code's CLI-generated authentication-failure assistant event.

    Claude Code reports a dead login as a synthetic stream-json assistant
    message (``model == "<synthetic>"``) whose structured error is
    ``authentication_failed``. This is the harness CLI failing to authenticate,
    not a model turn and never reviewer analysis.
    """
    if event.get("type") != "assistant":
        return False
    message = event.get("message")
    if not isinstance(message, Mapping):
        return False
    if message.get("model") != "<synthetic>":
        return False
    error = message.get("error", event.get("error"))
    if error == "authentication_failed":
        return True
    return isinstance(error, Mapping) and error.get("type") == "authentication_failed"


def claude_harness_auth_evidence(text: str) -> str | None:
    """The evidence line when ``text`` is Claude Code's dead-credential stream.

    The match is structural, never prose: exactly one assistant event, which is
    the CLI's synthetic ``authentication_failed`` message, plus an erroring
    terminal ``result`` event whose authoritative ``num_turns`` is 1. The
    ``num_turns`` pin is what keeps an authentication failure after real work
    from being rewritten into a launch failure when the matcher is applied to
    the stream-json-filtered tail (where ordinary assistant turns are hidden).
    """
    assistant_lines: list[str] = []
    result_is_single_error_turn = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "assistant":
            if is_claude_synthetic_auth_assistant(event):
                assistant_lines.append(stripped)
            else:
                assistant_lines.append("")
        elif event.get("type") == "result" and event.get("is_error") is True:
            result_is_single_error_turn = event.get("num_turns") == 1

    if len(assistant_lines) == 1 and assistant_lines[0] and result_is_single_error_turn:
        return assistant_lines[0][:_HARNESS_AUTH_EVIDENCE_MAX_CHARS]
    return None


def devin_harness_auth_evidence(text: str) -> str | None:
    """The evidence line when ``text`` shows a devin-shell harness-auth failure.

    Returns the matching ``Error:`` line (clipped, stripped) -- the operator
    evidence carried on ``harness_auth_blocked`` -- or ``None``. Matches:

    - ``Error: Not logged in. Run `devin auth login` ...`` (``devin.exe`` too);
    - ``Error: ... Authentication required: invalid api key ...``;
    - ``Error: Unknown model: '<m>'`` whose following ``Available:`` list is
      EMPTY (nothing but whitespace after the header). An unknown model with a
      non-empty list is a config error and returns ``None``.

    The line must begin ``Error:`` (no leading text), so the phrase inside a
    quoted transcript line or log prose never classifies.
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("Error:"):
            continue
        body = line[len("Error:") :].strip()
        if _DEVIN_NOT_LOGGED_IN.match(body) or _DEVIN_INVALID_API_KEY.search(body):
            return line.strip()[:_HARNESS_AUTH_EVIDENCE_MAX_CHARS]
        if _DEVIN_UNKNOWN_MODEL.match(body):
            rest = lines[index + 1 :]
            if (
                rest
                and _DEVIN_AVAILABLE_HEADER.match(rest[0].strip())
                and not any(tail_line.strip() for tail_line in rest[1:])
            ):
                return f"{line.strip()} | Available: (empty)"[:_HARNESS_AUTH_EVIDENCE_MAX_CHARS]
    return None


# Headless permission-denial signature (issue #2010): a ``claude -p`` session
# that cannot answer a permission prompt ends by asking the operator to
# approve command execution. That is a config defect, not a blocked task, so
# it gets its own failure kind (``permission_denied``) instead of escalating.
# Lives here (a leaf module) so both ``claude_code`` and ``worker_fate`` can
# import it without an import cycle; originally added in claude_code.py.
PERMISSION_DENIED_FAILURE_KIND = "permission_denied"
_HEADLESS_PERMISSION_DENIAL_PATTERN = re.compile(
    r"approve\s+(?:the\s+)?(?:command|bash|tool)\s+execution|"
    r"requires?\s+(?:your\s+)?approval|"
    r"(?:command|tool)\s+(?:was|were)\s+(?:denied|not\s+allowed)|"
    r"permission\s+to\s+run\s+(?:this|these|the)\s+(?:command|bash)",
    re.IGNORECASE,
)


def is_headless_permission_denial(text: str) -> bool:
    """True when ``text`` (a log tail or outcome detail) shows the headless
    permission-denial signature."""
    return bool(_HEADLESS_PERMISSION_DENIAL_PATTERN.search(text))


def match_throttle_tail(tail: str, markers: Sequence[str]) -> tuple[bool, int | None]:
    """Match ``tail`` against ``markers`` (case-insensitive substrings).

    Returns ``(matched, reset_minutes)``:
    - ``matched`` is True when any marker is found in ``tail``.
    - ``reset_minutes`` is the parsed "resets in [N hours] [M minutes]" total
      (in minutes) when the tail matched and included one, else None (callers apply their own
      default cooldown in that case). Always None when ``matched`` is False.
    """
    tail_lower = tail.lower()
    matched = any(marker.lower() in tail_lower for marker in markers)
    if not matched:
        return False, None
    return True, _parse_reset_in_minutes(tail)


def match_quota_tail(tail: str, markers: Sequence[str]) -> bool:
    """Match ``tail`` against the provider quota-exhaustion signature.

    The structured signal is checked FIRST (issue #1684): a tail carrying
    ``"cognition.ai/errorKind": "resource_exhausted"`` is quota-exhausted
    regardless of the prose around it — the Devin CLI has already drifted
    the sentence once ("daily" → "weekly") and will drift it again. The
    ``markers`` list (``RuntimeConfig.quota_error_markers``) is the prose
    fallback for tails with no structured trailer (older provider
    messages, other CLIs) and is deliberately period-agnostic — the
    default ``"usage quota has been exhausted"`` matches daily, weekly,
    monthly, or any future period word. Operators extend it via config
    without a code change, mirroring ``throttle_error_markers``.

    Returns True when either signal matches.
    """
    if _RESOURCE_EXHAUSTED_PATTERN.search(tail):
        return True
    tail_lower = tail.lower()
    return any(marker.lower() in tail_lower for marker in markers)


def parse_reset_clock_time(tail: str, now: datetime) -> datetime | None:
    """Parse a "resets H:MMam/pm (IANA zone)" notice into the next UTC datetime.

    Claude Code's session-limit death message names the reset as a clock
    time in an IANA timezone (e.g. "resets 1:20am (America/Los_Angeles)"),
    not as "resets in N minutes". This parser resolves the next occurrence
    of that clock time in the named zone relative to ``now``: if today's
    occurrence has already passed (in that zone), the reset is tomorrow at
    that clock time. The result is a timezone-aware UTC datetime.

    Returns ``None`` when the tail carries no clock-time reset notice, or
    when the named zone cannot be loaded (e.g. ``tzdata`` not installed on
    a host without system tz data). Callers fall back to a fixed cooldown
    in that case rather than guessing the offset — a wrong offset would
    either re-spend into a still-closed window or stall far longer than the
    provider intends (issue #612).

    ``now`` must be timezone-aware (UTC). It is the reference for the
    "today vs tomorrow" decision; passing a fixed ``now`` in tests makes
    the result deterministic regardless of when the test runs.
    """
    match = _RESETS_CLOCK_PATTERN.search(tail)
    if match is None:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    meridiem = match.group(3).lower()
    zone_name = match.group(4).strip()

    # 12-hour → 24-hour: 12am → 0, 12pm → 12, else add 12 for pm.
    if meridiem == "am":
        if hour == 12:
            hour = 0
    else:  # pm
        if hour != 12:
            hour += 12

    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        # Unknown/unavailable zone — do not guess the offset (issue #612).
        return None

    now_in_zone = now.astimezone(zone)
    candidate = now_in_zone.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now_in_zone:
        candidate += timedelta(days=1)
    return candidate.astimezone(UTC)


__all__ = [
    "HARNESS_AUTH_FAILED_KIND",
    "PROVIDER_THROTTLE_FAILURE_KINDS",
    "claude_harness_auth_evidence",
    "devin_harness_auth_evidence",
    "is_claude_synthetic_auth_assistant",
    "is_provider_auth_failure",
    "is_provider_throttle_failure",
    "match_quota_tail",
    "match_throttle_tail",
    "parse_reset_clock_time",
]
