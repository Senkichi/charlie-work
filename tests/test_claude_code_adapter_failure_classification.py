from __future__ import annotations

import json
import os
from pathlib import Path

from charlie_work.config import (
    OrchestratorConfig,
    RuntimeConfig,
)
from charlie_work import worker_fate
from charlie_work.sidecar_failure import record_sidecar_failure


def _classify_session_failure(log_path, *args, adapter_kind="claude-code", **kwargs):
    return worker_fate.classify_for(adapter_kind, log_path, *args, **kwargs)


def test_classify_session_failure_rate_limit_with_reset_time(tmp_path: Path) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind == "rate_limited"
    assert throttled_until is not None
    assert "T" in throttled_until
    assert "Z" in throttled_until


def test_classify_session_failure_quota_exhausted(tmp_path: Path) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Some work done...\n"
        "Error: daily usage quota has been exhausted. Please try again tomorrow.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind == "quota_exhausted"
    assert throttled_until is not None
    assert "T" in throttled_until
    assert "Z" in throttled_until


def test_classify_session_failure_includes_resume_margin(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Error: Reached overall message rate limit. Your limit will reset in 3 minutes.\n",
        encoding="utf-8",
    )

    now = datetime.now(UTC)
    os.utime(log_path, (now.timestamp(), now.timestamp()))
    failure_kind, throttled_until = _classify_session_failure(
        log_path, resume_margin_seconds=90, now=now
    )

    assert failure_kind == "rate_limited"
    assert throttled_until is not None
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected = (now + timedelta(minutes=3, seconds=90)).replace(microsecond=0)
    assert parsed == expected


def test_update_worker_record_with_failure_classification_includes_resume_margin(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime, timedelta

    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    sidecar_path = sessions_dir / "issue-42.claude.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 42,
                "branch": "agent/issue-42",
                "worktree_path": "/tmp/wt/issue-42",
                "prompt_path": "p.md",
                "command": ["claude", "-p"],
                "pid": 1234,
                "started_at": "2026-01-01T00:00:00Z",
                "log_path": str(sessions_dir / "issue-42.claude.log"),
                "error": None,
            }
        ),
        encoding="utf-8",
    )

    log_path = sessions_dir / "issue-42.claude.log"
    log_path.write_text(
        "Error: Reached overall message rate limit. Your limit will reset in 5 minutes.\n",
        encoding="utf-8",
    )

    config = OrchestratorConfig(runtime=RuntimeConfig(throttle_resume_margin_s=90))
    now = datetime.now(UTC)
    os.utime(log_path, (now.timestamp(), now.timestamp()))
    failure_kind, throttled_until = record_sidecar_failure(
        "claude-code", sessions_dir, 42, config=config, now=now
    )

    assert failure_kind == "rate_limited"
    assert throttled_until is not None
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected = (now + timedelta(minutes=5, seconds=90)).replace(microsecond=0)
    assert parsed == expected


def _make_worker_sidecar(sessions_dir: Path, issue_number: int, log_path: Path) -> Path:
    sidecar_path = sessions_dir / f"issue-{issue_number}.claude.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": issue_number,
                "branch": f"agent/issue-{issue_number}",
                "worktree_path": "/tmp/wt",
                "prompt_path": "p.md",
                "command": ["claude", "-p"],
                "pid": 1234,
                "started_at": "2026-01-01T00:00:00Z",
                "log_path": str(log_path),
                "error": None,
            }
        ),
        encoding="utf-8",
    )
    return sidecar_path


def test_classify_session_failure_tool_rejected_is_not_throttle(tmp_path: Path) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Error: A tool was rejected by the user.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind is None
    assert throttled_until is None


def test_update_worker_record_tool_rejected_is_not_rate_limited(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    log_path = sessions_dir / "issue-42.claude.log"
    log_path.write_text(
        "Error: A tool was rejected by the user.\n",
        encoding="utf-8",
    )
    sidecar_path = _make_worker_sidecar(sessions_dir, 42, log_path)

    failure_kind, throttled_until = record_sidecar_failure(
        "claude-code", sessions_dir, 42, fallback_kind="stalled"
    )

    assert failure_kind == "stalled"
    assert throttled_until is None
    updated_sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert updated_sidecar["failure_kind"] == "stalled"


def test_update_worker_record_custom_throttle_markers(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    log_path = sessions_dir / "issue-42.claude.log"
    log_path.write_text(
        "Error: provider-specific frobnicate limit exceeded\n",
        encoding="utf-8",
    )
    sidecar_path = _make_worker_sidecar(sessions_dir, 42, log_path)

    config = OrchestratorConfig(
        runtime=RuntimeConfig(throttle_error_markers=("frobnicate limit exceeded",))
    )
    failure_kind, throttled_until = record_sidecar_failure(
        "claude-code", sessions_dir, 42, config=config
    )

    assert failure_kind == "rate_limited"
    assert throttled_until is not None
    updated_sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert updated_sidecar["failure_kind"] == "rate_limited"


def test_classify_session_failure_provider_auth_401(tmp_path: Path) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Working...\nError: 401 Unauthorized. Invalid API key.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind == "provider_auth"
    assert throttled_until is not None
    assert "T" in throttled_until
    assert "Z" in throttled_until


def test_classify_session_failure_provider_auth_403(tmp_path: Path) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Working...\nError: 403 Forbidden. Authentication failed.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind == "provider_auth"
    assert throttled_until is not None


def test_classify_session_failure_provider_auth_invalid_key(tmp_path: Path) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Working...\nError: invalid api key provided. Please check your configuration.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind == "provider_auth"
    assert throttled_until is not None


def test_classify_session_failure_provider_auth_not_for_claude_code(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Working...\nError: 401 Unauthorized. Invalid API key.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind is None
    assert throttled_until is None


def test_classify_session_failure_throttle_not_misclassified_as_auth(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Working...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind == "rate_limited"
    assert throttled_until is not None


def test_classify_session_failure_provider_auth_cooldown_24h(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    log_path = tmp_path / "session.claude.log"
    log_path.write_text("Error: 401 Unauthorized\n", encoding="utf-8")

    now = datetime.now(UTC)
    failure_kind, throttled_until = _classify_session_failure(
        log_path, adapter_kind="api", now=now
    )

    assert failure_kind == "provider_auth"
    parsed = datetime.fromisoformat(throttled_until.replace("Z", "+00:00"))
    expected = (now + timedelta(hours=24)).replace(microsecond=0)
    assert parsed == expected


def test_update_worker_record_api_provider_auth_classification(
    tmp_path: Path,
) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    sidecar_path = sessions_dir / "issue-42.api.json"
    sidecar_path.write_text(
        json.dumps(
            {
                "issue_number": 42,
                "branch": "agent/issue-42",
                "worktree_path": "/tmp/wt/issue-42",
                "prompt_path": "p.md",
                "command": ["claude", "-p"],
                "pid": 1234,
                "started_at": "2026-01-01T00:00:00Z",
                "log_path": str(sessions_dir / "issue-42.claude.log"),
                "error": None,
                "adapter_kind": "api",
                "provider": "example",
            }
        ),
        encoding="utf-8",
    )

    log_path = sessions_dir / "issue-42.claude.log"
    log_path.write_text("Error: 403 Forbidden. Authentication failed.\n", encoding="utf-8")

    failure_kind, throttled_until = record_sidecar_failure("api", sessions_dir, 42)

    assert failure_kind == "provider_auth"
    assert throttled_until is not None

    updated_sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    assert updated_sidecar["failure_kind"] == "provider_auth"


def test_update_worker_record_api_sidecar_path_correct(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()

    claude_sidecar = sessions_dir / "issue-42.claude.json"
    claude_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 42,
                "log_path": str(sessions_dir / "issue-42.claude.log"),
                "error": None,
            }
        ),
        encoding="utf-8",
    )
    api_sidecar = sessions_dir / "issue-42.api.json"
    api_sidecar.write_text(
        json.dumps(
            {
                "issue_number": 42,
                "log_path": str(sessions_dir / "issue-42.claude.log"),
                "error": None,
            }
        ),
        encoding="utf-8",
    )

    log_path = sessions_dir / "issue-42.claude.log"
    log_path.write_text("Error: 401 Unauthorized\n", encoding="utf-8")

    failure_kind, _ = record_sidecar_failure("api", sessions_dir, 42)

    assert failure_kind == "provider_auth"
    api_updated = json.loads(api_sidecar.read_text(encoding="utf-8"))
    assert api_updated["failure_kind"] == "provider_auth"
    claude_updated = json.loads(claude_sidecar.read_text(encoding="utf-8"))
    assert "failure_kind" not in claude_updated


def test_classify_session_failure_provider_auth_numeric_substring_no_false_positive(
    tmp_path: Path,
) -> None:
    false_positive_tails = [
        "Processed 4034 files in 14013 ms.\n",
        "Error code 14013: connection reset by peer.\n",
        "Issue #4019 closed, PR #4032 merged.\n",
        "Remaining tokens: 4019, cache hits: 4031.\n",
    ]
    for tail in false_positive_tails:
        log_path = tmp_path / "session.claude.log"
        log_path.write_text(tail, encoding="utf-8")

        failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

        assert failure_kind is None, (
            f"numeric substring falsely matched provider_auth for tail: {tail!r}"
        )
        assert throttled_until is None


def test_classify_session_failure_provider_auth_word_boundary_still_matches(
    tmp_path: Path,
) -> None:
    real_auth_tails = [
        "Error: 401 Unauthorized\n",
        "HTTP 403 Forbidden\n",
        "status=401, message=invalid key\n",
        "401\n",
        "code:403\n",
    ]
    for tail in real_auth_tails:
        log_path = tmp_path / "session.claude.log"
        log_path.write_text(tail, encoding="utf-8")

        failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

        assert failure_kind == "provider_auth", (
            f"real auth tail no longer matched for tail: {tail!r}"
        )
        assert throttled_until is not None


def test_classify_session_failure_provider_suspended_insufficient_balance(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Working...\n"
        "Error: suspended due to insufficient balance, please recharge your "
        "account or check your plan and billing details.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind == "provider_suspended"
    assert throttled_until is None


def test_classify_session_failure_provider_suspended_account_suspended(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Error: Your account is suspended. Please update your billing details.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind == "provider_suspended"
    assert throttled_until is None


def test_classify_session_failure_provider_suspended_not_for_claude_code(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Error: suspended due to insufficient balance, please recharge.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path)

    assert failure_kind is None
    assert throttled_until is None


def test_classify_session_failure_provider_suspended_takes_precedence_over_throttle(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Error: rate limit exceeded.\n"
        "Error: suspended due to insufficient balance, please recharge your account.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind == "provider_suspended"
    assert throttled_until is None


def test_classify_session_failure_genuine_429_keeps_rate_limited(tmp_path: Path) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Working...\n"
        "Error: Reached overall message rate limit. Please try again later. "
        "Your limit will reset in 10 minutes.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind == "rate_limited"
    assert throttled_until is not None


def test_classify_session_failure_provider_suspended_quoted_prose_not_matched(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Reviewing PR #1426...\n"
        '    log_path.write_text("Error: suspended due to insufficient '
        'balance, please recharge your account")\n'
        "The regex matches `suspended due to insufficient balance` and "
        "`recharge your account` phrases.\n"
        "Ran tests.\n"
        "Error: test failed: assertion error in test_worker.py\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind is None
    assert throttled_until is None


def test_classify_session_failure_provider_suspended_402_status_anchor(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "session.claude.log"
    log_path.write_text(
        "Working...\n"
        "Request failed: 402 Payment Required - insufficient balance, please "
        "recharge your account.\n",
        encoding="utf-8",
    )

    failure_kind, throttled_until = _classify_session_failure(log_path, adapter_kind="api")

    assert failure_kind == "provider_suspended"
    assert throttled_until is None
