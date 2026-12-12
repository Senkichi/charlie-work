"""The watcher's ``CLOUD_UNAVAILABLE`` marker classifies as ``cloud_unavailable``.

Classification keys on a log line that begins with the marker, not on the
watcher's exit code, and only for harnesses whose profile opts in. A provider
limit in the echoed CLI output wins over the marker; a JSON error body echoed
from the fire endpoint is not matched and leaves the marker to classify.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from charlie_work.adapter_fate_profile import classify_for, profile_for
from charlie_work.cloud_session import watch
from charlie_work.failure_classifier import (
    CLOUD_UNAVAILABLE_COOLDOWN,
    CLOUD_UNAVAILABLE_MARKER,
    classify_failure,
    log_is_stream_json,
)
from charlie_work.harnesses import HARNESS_REGISTRY, WORKER_HARNESSES
from charlie_work.role_quota_ledger import RESTRICTING_FAILURE_KINDS
from charlie_work.throttle_signatures import (
    PROVIDER_THROTTLE_FAILURE_KINDS,
    is_provider_throttle_failure,
)

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
TAIL_BYTES = 2048


def _log(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "issue-7.cloud.log"
    path.write_text(text, encoding="utf-8")
    return path


def test_marker_classifies_as_cloud_unavailable_with_a_cooldown(tmp_path: Path) -> None:
    log = _log(tmp_path, "CLOUD_UNAVAILABLE: no cloud session was created (exit 1)\nboom\n")
    kind, until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind == "cloud_unavailable"
    assert until is not None
    assert datetime.fromisoformat(until) == NOW + CLOUD_UNAVAILABLE_COOLDOWN


def test_a_provider_limit_in_the_echoed_output_wins_over_the_marker(tmp_path: Path) -> None:
    log = _log(
        tmp_path,
        "usage limit reached\nCLOUD_UNAVAILABLE: no cloud session was created (exit 1)\n",
    )
    kind, _until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind in {"rate_limited", "quota_exhausted"}


def _watcher_failed_start_log(echo: str) -> str:
    """What the watcher writes for a failed start whose CLI printed ``echo``."""
    lines = ["cloud: starting"]
    watch._log_unavailable(lines.append, "no cloud session was created (exit 1)", echo)
    return "\n".join(lines) + "\n"


def test_a_failed_start_with_a_long_echo_still_classifies(tmp_path: Path) -> None:
    echo = "".join(f"line {n:04d} of the cloud CLI output\n" for n in range(400))
    assert len(echo) > 10_000
    log = _log(tmp_path, _watcher_failed_start_log(echo))
    kind, _until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind == "cloud_unavailable"


def test_a_limit_inside_a_long_echo_still_wins_over_the_marker(tmp_path: Path) -> None:
    echo = "x" * 8000 + "\nusage limit reached\n" + "y" * 100
    log = _log(tmp_path, _watcher_failed_start_log(echo))
    kind, _until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind in {"rate_limited", "quota_exhausted"}


def test_a_json_error_body_from_the_fire_endpoint_is_not_a_provider_limit(
    tmp_path: Path,
) -> None:
    message = "Rate limit exceeded: usage limit reached for this trigger"
    body = json.dumps({"type": "error", "error": {"type": "rate_limit_error", "message": message}})
    log = _log(tmp_path, _watcher_failed_start_log(body))
    kind, until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind == "cloud_unavailable"
    assert until is not None
    assert datetime.fromisoformat(until) == NOW + CLOUD_UNAVAILABLE_COOLDOWN

    plain_dir = tmp_path / "plain"
    plain_dir.mkdir()
    plain = _log(plain_dir, _watcher_failed_start_log(message))
    plain_kind, _until = classify_failure(plain, cloud_marker_detection=True, now=NOW)
    assert plain_kind in {"rate_limited", "quota_exhausted"}


def test_a_stream_json_log_cut_inside_a_plain_line_still_sees_the_marker(
    tmp_path: Path,
) -> None:
    body = json.dumps({"type": "error", "error": {"type": "api_error", "message": "z" * 1300}})
    marker_line = f"{CLOUD_UNAVAILABLE_MARKER}: no cloud session was created (exit 1)\n"
    text = "a" * 800 + "\n" + body + "\n" + marker_line
    assert len(text) > TAIL_BYTES
    assert text[-TAIL_BYTES:].startswith("a")
    assert log_is_stream_json(text)
    log = _log(tmp_path, text)
    kind, _until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind == "cloud_unavailable"


def test_marker_is_ignored_for_harnesses_that_do_not_opt_in(tmp_path: Path) -> None:
    log = _log(tmp_path, "CLOUD_UNAVAILABLE: quoted in some tool output\n")
    assert classify_failure(log, now=NOW) == (None, None)


def test_a_timeout_or_bad_outcome_is_not_unavailability(tmp_path: Path) -> None:
    log = _log(tmp_path, "CLOUD_SESSION_TIMEOUT: no outcome after 120 minutes\n")
    assert classify_failure(log, cloud_marker_detection=True, now=NOW) == (None, None)


def test_cloud_unavailable_restricts_the_entry() -> None:
    assert "cloud_unavailable" in RESTRICTING_FAILURE_KINDS


def test_cloud_unavailable_is_exempt_from_the_death_caps() -> None:
    assert RESTRICTING_FAILURE_KINDS <= PROVIDER_THROTTLE_FAILURE_KINDS
    assert is_provider_throttle_failure("cloud_unavailable")


def test_the_marker_matches_the_one_the_watcher_writes() -> None:
    assert CLOUD_UNAVAILABLE_MARKER == watch.MARK_UNAVAILABLE


def test_a_marker_quoted_mid_line_never_classifies(tmp_path: Path) -> None:
    log = _log(tmp_path, "tool output: CLOUD_UNAVAILABLE: quoted mid-line\nmore output\n")
    assert classify_failure(log, cloud_marker_detection=True, now=NOW) == (None, None)


def test_the_marker_needs_its_colon(tmp_path: Path) -> None:
    log = _log(tmp_path, "CLOUD_UNAVAILABLE_BUT_NOT_THE_MARKER\n")
    assert classify_failure(log, cloud_marker_detection=True, now=NOW) == (None, None)


def test_a_marker_after_other_watcher_lines_classifies(tmp_path: Path) -> None:
    log = _log(tmp_path, "starting watcher\nCLOUD_UNAVAILABLE: could not clear a branch\n")
    kind, _until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind == "cloud_unavailable"


def test_a_marker_in_a_long_log_still_classifies(tmp_path: Path) -> None:
    log = _log(tmp_path, "x" * 5000 + "\nCLOUD_UNAVAILABLE: no cloud session was created\nboom\n")
    kind, _until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind == "cloud_unavailable"


def test_a_tail_cut_inside_a_quoting_line_never_classifies(tmp_path: Path) -> None:
    quoted = "CLOUD_UNAVAILABLE: quoted mid-line\n"
    text = "a" * 5000 + "see " + quoted + "b" * (TAIL_BYTES - len(quoted) - 1) + "\n"
    assert text[-TAIL_BYTES:].startswith(CLOUD_UNAVAILABLE_MARKER)
    log = _log(tmp_path, text)
    assert classify_failure(log, cloud_marker_detection=True, now=NOW) == (None, None)


def test_the_claude_cloud_profile_opts_in_and_no_other_harness_does() -> None:
    profiles = {
        harness: profile_for(HARNESS_REGISTRY[harness].adapter_kind)
        for harness in WORKER_HARNESSES
    }
    assert None not in profiles.values()
    assert {harness for harness, p in profiles.items() if p.cloud_marker_detection} == {
        "claude-cloud"
    }


@pytest.mark.parametrize(
    ("adapter_kind", "expected"),
    [("claude-cloud", "cloud_unavailable"), ("claude-code", None), ("opencode", None)],
)
def test_classify_for_passes_the_profile_flag(
    tmp_path: Path, adapter_kind: str, expected: str | None
) -> None:
    log = _log(tmp_path, "CLOUD_UNAVAILABLE: no cloud session was created (exit 1)\n")
    kind, _until = classify_for(adapter_kind, log, now=NOW)
    assert kind == expected
