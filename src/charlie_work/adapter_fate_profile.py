from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .config import OrchestratorConfig
from .failure_classifier import classify_failure
from .throttle_signatures import claude_harness_auth_evidence, devin_harness_auth_evidence
from .worker import WorkerView


@dataclass(frozen=True)
class SidecarAccess:
    path: Callable[[Path, int], Path]
    write: Callable[[Path, dict[str, Any]], None]
    terminal_suffix: str
    failure_source: str


@dataclass(frozen=True)
class AdapterFateProfile:
    harness: str
    view_kinds: frozenset[str]
    account_error_detection: bool
    headless_permission_detection: bool
    record_failure: Callable[..., tuple[str | None, str | None]] | None
    over_budget: Callable[[WorkerView, OrchestratorConfig], bool] | None
    writes_terminal_record: bool
    log_digest: Callable[[str], str] | None = None
    quota_reset: Callable[[str], timedelta | None] | None = None
    harness_auth_evidence: Callable[[str], str | None] | None = None
    releases_blocked_tool: bool = False
    sidecar: SidecarAccess | None = None
    cloud_marker_detection: bool = False


_PROFILES: dict[str, AdapterFateProfile] | None = None


def _opencode_quota_reset(tail: str) -> timedelta | None:
    from . import opencode_limits

    return opencode_limits.go_quota_reset(tail)


def _bound_record_failure(view_kind: str) -> Callable[..., tuple[str | None, str | None]]:
    def record_failure(*args: Any, **kwargs: Any) -> tuple[str | None, str | None]:
        from . import sidecar_failure

        return sidecar_failure.record_sidecar_failure(view_kind, *args, **kwargs)

    return record_failure


def _devin_sidecar_path(sessions_dir: Path, number: int) -> Path:
    from . import devin_shell

    return devin_shell._sidecar_path(sessions_dir, number)


def _devin_write_sidecar(path: Path, payload: dict[str, Any]) -> None:
    from . import devin_shell

    devin_shell._write_json(path, payload)


def _claude_record_sidecar_path(view_kind: str) -> Callable[[Path, int], Path]:
    def sidecar_path(sessions_dir: Path, number: int) -> Path:
        from . import claude_code

        return claude_code._sidecar_path(sessions_dir, number, view_kind)

    return sidecar_path


def _claude_record_write_sidecar(path: Path, payload: dict[str, Any]) -> None:
    from . import claude_code

    claude_code._write_json_atomic(path, payload)


def _claude_record_sidecar(view_kind: str) -> SidecarAccess:
    from . import claude_code

    return SidecarAccess(
        path=_claude_record_sidecar_path(view_kind),
        write=_claude_record_write_sidecar,
        terminal_suffix=claude_code._sidecar_suffix(view_kind),
        failure_source="worker_failure_classification",
    )


def _build_profiles() -> dict[str, AdapterFateProfile]:
    from .harnesses import WORKER_HARNESSES
    from .opencode_log import provider_error_digest

    by_harness = {
        "devin-shell": AdapterFateProfile(
            harness="devin-shell",
            view_kinds=frozenset({"devin"}),
            account_error_detection=False,
            headless_permission_detection=False,
            record_failure=_bound_record_failure("devin"),
            over_budget=None,
            writes_terminal_record=True,
            harness_auth_evidence=devin_harness_auth_evidence,
            sidecar=SidecarAccess(
                path=_devin_sidecar_path,
                write=_devin_write_sidecar,
                terminal_suffix="devin",
                failure_source="devin_failure_classification",
            ),
        ),
        "claude-code": AdapterFateProfile(
            harness="claude-code",
            view_kinds=frozenset({"claude-code"}),
            account_error_detection=False,
            headless_permission_detection=True,
            record_failure=_bound_record_failure("claude-code"),
            over_budget=None,
            writes_terminal_record=True,
            harness_auth_evidence=claude_harness_auth_evidence,
            sidecar=_claude_record_sidecar("claude-code"),
        ),
        "api": AdapterFateProfile(
            harness="api",
            view_kinds=frozenset({"api"}),
            account_error_detection=True,
            headless_permission_detection=True,
            record_failure=_bound_record_failure("api"),
            over_budget=_api_over_budget,
            writes_terminal_record=True,
            sidecar=_claude_record_sidecar("api"),
        ),
        "opencode": AdapterFateProfile(
            harness="opencode",
            view_kinds=frozenset({"opencode"}),
            account_error_detection=False,
            headless_permission_detection=False,
            record_failure=_bound_record_failure("opencode"),
            over_budget=None,
            writes_terminal_record=True,
            log_digest=provider_error_digest,
            quota_reset=_opencode_quota_reset,
            releases_blocked_tool=True,
            sidecar=_claude_record_sidecar("opencode"),
        ),
        "claude-cloud": AdapterFateProfile(
            harness="claude-cloud",
            view_kinds=frozenset({"claude-cloud"}),
            account_error_detection=False,
            headless_permission_detection=False,
            record_failure=_bound_record_failure("claude-cloud"),
            over_budget=None,
            writes_terminal_record=True,
            log_digest=None,
            quota_reset=None,
            releases_blocked_tool=False,
            sidecar=_claude_record_sidecar("claude-cloud"),
            cloud_marker_detection=True,
        ),
        "command": AdapterFateProfile(
            harness="command",
            view_kinds=frozenset({"command"}),
            account_error_detection=False,
            headless_permission_detection=False,
            record_failure=None,
            over_budget=None,
            writes_terminal_record=False,
        ),
        "manual": AdapterFateProfile(
            harness="manual",
            view_kinds=frozenset({"manual"}),
            account_error_detection=False,
            headless_permission_detection=False,
            record_failure=None,
            over_budget=None,
            writes_terminal_record=False,
        ),
    }
    if {p.harness for p in by_harness.values()} != WORKER_HARNESSES:
        raise AssertionError(
            "adapter_fate_profile._build_profiles must declare exactly the harnesses "
            "harnesses.WORKER_HARNESSES declares valid -- keep both in sync "
            "(adapters.py #1513 completeness-assert pattern)"
        )
    return by_harness


def _api_over_budget(view: WorkerView, config: OrchestratorConfig) -> bool:
    from . import worker

    return worker._api_session_over_budget(view, config)


def profile_for(adapter_kind: str) -> AdapterFateProfile | None:
    global _PROFILES
    if _PROFILES is None:
        by_harness = _build_profiles()
        _PROFILES = {
            view_kind: profile
            for profile in by_harness.values()
            for view_kind in profile.view_kinds
        }
    return _PROFILES.get(adapter_kind)


def classify_for(
    adapter_kind: str,
    log_path: Path,
    throttle_error_markers: Sequence[str] | None = None,
    *,
    quota_error_markers: Sequence[str] | None = None,
    resume_margin_seconds: int = 0,
    now: datetime | None = None,
    harness_auth: bool = True,
) -> tuple[str | None, str | None]:
    profile = profile_for(adapter_kind)
    if profile is None:
        return None, None
    return classify_failure(
        log_path,
        throttle_error_markers,
        quota_error_markers=quota_error_markers,
        resume_margin_seconds=resume_margin_seconds,
        account_error_detection=profile.account_error_detection,
        headless_permission_detection=profile.headless_permission_detection,
        cloud_marker_detection=profile.cloud_marker_detection,
        now=now,
        log_digest=profile.log_digest,
        quota_reset=profile.quota_reset,
        harness_auth_evidence=profile.harness_auth_evidence if harness_auth else None,
    )
