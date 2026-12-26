from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from charlie_work import tee_splitter
from charlie_work.adapter_fate_profile import profile_for
from charlie_work.config import OrchestratorConfig, SignatureRule
from charlie_work.dead_worker_classification import (
    _terminal_is_throttle_error,
    classify_clean_exit_throttle,
)
from charlie_work.failure_classifier import (
    classify_failure,
    log_is_stream_json,
    signature_match_text,
)
from charlie_work.post_mortem import _classify_worker_blocked_from_log_tail


def _dumps(value: object) -> str:
    return json.dumps(value)


def _tool_result_event(text: str) -> str:
    return _dumps(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": text}],
            },
        }
    )


def _assistant_tool_use_event(minutes_ago: int) -> str:
    timestamp = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    return _dumps(
        {
            "type": "assistant",
            "timestamp": timestamp,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "src/x.py"}}
                ],
            },
        }
    )


def test_signature_match_text_keeps_cli_own_error_output() -> None:
    signature = "Rate limit exceeded. Resets in 15 minutes."
    system_line = _dumps({"type": "system", "subtype": "init", "message": signature})
    rate_line = _dumps({"type": "rate_limit_event", "message": signature})
    kept = signature_match_text(f"{system_line}\n{rate_line}\n")
    assert system_line in kept
    assert rate_line in kept

    error_result = _dumps(
        {
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "result": signature,
        }
    )
    assert signature_match_text(f"{error_result}\n") == error_result

    success_result = _dumps(
        {"type": "result", "subtype": "success", "is_error": False, "result": signature}
    )
    assert signature_match_text(f"{success_result}\n") == ""


def test_signature_match_text_drops_assistant_and_user_bodies() -> None:
    text = (
        _assistant_tool_use_event(minutes_ago=1)
        + "\n"
        + _tool_result_event("Rate limit exceeded. Resets in 15 minutes.")
        + "\n"
    )
    assert signature_match_text(text) == ""


def test_signature_match_text_plain_tail_passthrough() -> None:
    plain = "shim started\nRate limit exceeded. Resets in 15 minutes.\n"
    assert signature_match_text(plain) == plain


def test_signature_match_text_cut_drops_partial_first_line() -> None:
    signature = "Rate limit exceeded. Resets in 15 minutes."
    fragment = signature + " (the 2KB slice cut this event line)"
    tail = f"{fragment}\n{_dumps({'type': 'result', 'is_error': True, 'result': 'fatal line'})}\n"
    assert signature in signature_match_text(tail, stream_json=True)
    assert signature_match_text(tail, cut=True, stream_json=True) == _dumps(
        {"type": "result", "is_error": True, "result": "fatal line"}
    )

    plain = f"{fragment}\nWorker still healthy.\n"
    assert signature_match_text(plain, cut=True) == plain
    assert signature_match_text(plain) == plain


def test_classify_failure_plain_last_line_over_2kb_still_classifies(tmp_path: Path) -> None:
    throttle = ("x" * 2200) + "Rate limit exceeded. Resets in 15 minutes."
    throttle_log = tmp_path / "plain-throttle.log"
    throttle_log.write_text(f"shim started\n{throttle}", encoding="utf-8")
    kind, until = classify_failure(
        throttle_log, OrchestratorConfig().runtime.throttle_error_markers
    )
    assert kind == "rate_limited"
    assert until is not None

    denial = ("x" * 2200) + DENIAL_TEXT
    denial_log = tmp_path / "plain-denial.log"
    denial_log.write_text(f"shim started\n{denial}", encoding="utf-8")
    kind, until = classify_failure(denial_log, headless_permission_detection=True)
    assert kind == "permission_denied"
    assert until is None


DENIAL_TEXT = (
    "I could not run the tests. If you approve command execution, I can finish these steps."
)


def _straddle_log(tmp_path: Path, tail_line: str, signature: str) -> Path:
    log_text = _test_straddle_text(tail_line, signature)
    path = tmp_path / "straddle.log"
    path.write_text(log_text, encoding="utf-8")
    text = log_text[-2048:]
    assert len(text) < len(log_text)
    assert text.startswith("x")
    assert signature in text
    assert log_is_stream_json(log_text)
    return path


def test_classify_failure_large_tool_result_straddling_window_not_failure(
    tmp_path: Path,
) -> None:
    throttled = OrchestratorConfig().runtime.throttle_error_markers
    quoted = _straddle_log(
        tmp_path,
        _dumps({"type": "result", "subtype": "success", "is_error": False, "result": "All done."}),
        "Rate limit exceeded. Resets in 15 minutes.",
    )
    assert classify_failure(quoted, throttled) == (None, None)


def test_classify_failure_straddle_window_error_result_control(tmp_path: Path) -> None:
    throttled = OrchestratorConfig().runtime.throttle_error_markers
    death = _straddle_log(
        tmp_path,
        _dumps(
            {
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "result": "Rate limit exceeded. Resets in 15 minutes",
            }
        ),
        "",
    )
    kind, throttled_until = classify_failure(death, throttled)
    assert kind == "rate_limited"
    assert throttled_until is not None


def test_classify_failure_straddle_window_stderr_control(tmp_path: Path) -> None:
    throttled = OrchestratorConfig().runtime.throttle_error_markers
    death = _straddle_log(
        tmp_path,
        "Error: Rate limit exceeded. Resets in 15 minutes",
        "Rate limit exceeded. Resets in 15 minutes",
    )
    kind, throttled_until = classify_failure(death, throttled)
    assert kind == "rate_limited"
    assert throttled_until is not None


def test_post_mortem_log_tail_large_tool_result_straddling_not_blocked(
    tmp_path: Path,
) -> None:
    rules = (SignatureRule(pattern=r"Tool blocked:", kind="worker_blocked"),)
    signature = "Tool blocked: push not allowed"

    quoted = _straddle_log(
        tmp_path,
        _dumps({"type": "result", "subtype": "success", "is_error": False, "result": "All done."}),
        signature,
    )
    assert _classify_worker_blocked_from_log_tail(quoted, rules) is False

    hit = _straddle_log(tmp_path, f"{signature}\n", signature)
    assert _classify_worker_blocked_from_log_tail(hit, rules) is True

    plain = tmp_path / "hit-plain.log"
    plain.write_text(f"shim\n{signature}\n", encoding="utf-8")
    assert _classify_worker_blocked_from_log_tail(hit, rules) == (
        _classify_worker_blocked_from_log_tail(plain, rules)
    )


def test_terminal_is_throttle_error_cut_and_stream_json_quote_not_throttle() -> None:
    profile = profile_for("claude-code")
    signature = "Rate limit exceeded. Resets in 15 minutes."
    fragment = ("x" * 2048) + signature

    quoted_window = (
        f"{fragment}\n{_dumps({'type': 'result', 'is_error': False, 'result': 'all done'})}"
    )
    assert (
        _terminal_is_throttle_error(
            quoted_window, profile, OrchestratorConfig(), cut=True, stream_json=True
        )
        is False
    )

    stderr_window = f"{fragment}\nError: {signature}"
    assert (
        _terminal_is_throttle_error(
            stderr_window, profile, OrchestratorConfig(), cut=True, stream_json=True
        )
        is True
    )


def _clean_exit_sessions(tmp_path: Path, log_text: str) -> tuple[Path, Path]:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    log_path = sessions_dir / "issue-11.claude.log"
    log_path.write_text(log_text, encoding="utf-8")
    (sessions_dir / "issue-11.claude.json").write_text(
        _dumps(
            {
                "issue_number": 11,
                "branch": "agent/issue-11",
                "worktree_path": "",
                "prompt_path": "",
                "command": [],
                "pid": 5,
                "started_at": datetime.now(UTC).isoformat(),
                "log_path": str(log_path),
            }
        ),
        encoding="utf-8",
    )
    return sessions_dir, log_path


def test_clean_exit_throttle_large_tool_result_straddling_window_none(
    tmp_path: Path,
) -> None:
    sessions_dir, _ = _clean_exit_sessions(
        tmp_path,
        _test_straddle_text(
            _dumps(
                {"type": "result", "subtype": "success", "is_error": False, "result": "All done."}
            ),
            "Rate limit exceeded. Resets in 15 minutes",
        ),
    )
    assert classify_clean_exit_throttle({}, sessions_dir, 11, OrchestratorConfig()) is None


def test_clean_exit_throttle_stream_stderr_terminal_control(tmp_path: Path) -> None:
    sessions_dir, _ = _clean_exit_sessions(
        tmp_path,
        _test_straddle_text("Error: Rate limit exceeded. Resets in 15 minutes", ""),
    )
    resolved = classify_clean_exit_throttle({}, sessions_dir, 11, OrchestratorConfig())
    assert resolved is not None
    adapter_kind, evidence = resolved
    assert adapter_kind == "claude-code"
    assert evidence.kind == "rate_limited"


def _test_straddle_text(tail_line: str, signature: str) -> str:
    big_result_line = _dumps(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_1",
                        "content": "x" * 3400 + signature,
                    }
                ],
            },
        }
    )
    return (
        _dumps({"type": "system", "subtype": "init"})
        + "\n"
        + big_result_line
        + "\n"
        + tail_line
        + "\n"
    )


def test_tee_splitter_drops_unopenable_destination_and_keeps_draining(
    tmp_path: Path,
) -> None:
    log = tmp_path / "log.txt"
    events = tmp_path / "missing-dir" / "events.txt"
    result = subprocess.run(
        [
            sys.executable,
            str(Path(tee_splitter.__file__)),
            str(log),
            str(events),
        ],
        input="line-a\nline-b\n",
        encoding="utf-8",
        check=False,
        timeout=30,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8").splitlines() == ["line-a", "line-b"]
    assert not events.exists()
