from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from _heartbeat_check_fixtures import (
    _gh_dispatch,
    _load_heartbeat_check,
    _make_repo,
)
from charlie_work.config_deprecations import DEPRECATED_CONFIG_KEYS, DeprecatedConfigKey


@pytest.fixture(scope="module")
def hb() -> ModuleType:
    return _load_heartbeat_check()


def _issue(number: int, labels: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"number": number, "labels": [{"name": name} for name in labels]}


def test_check_armable_backlog_ok_when_runway_plenty(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    repo.config_path.write_text("dispatch:\n  max_concurrent_sessions: 3\n", encoding="utf-8")
    issues = [
        _issue(1, ("automated-ready",)),
        _issue(2, ("automated-ready",)),
        _issue(3, ("automated-ready",)),
    ]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=None, blocked_err="")
    assert not report.anomaly
    assert "plenty armed" in report.lines[0]
    assert "runway=3 floor=3" in report.lines[0]


def test_check_armable_backlog_ok_when_genuinely_empty(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    issues = [_issue(1, ("automated-ready",)), _issue(2, ("blocked",))]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=None, blocked_err="")
    assert not report.anomaly
    assert "genuinely empty" in report.lines[0]
    assert "runway=1 floor=3 armable=0" in report.lines[0]
    assert "gated=1" in report.lines[0]


def test_check_armable_backlog_anomaly_when_armable_nonempty(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    issues = [_issue(10), _issue(5)]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=None, blocked_err="")
    assert report.anomaly
    line = report.lines[0]
    assert "runway thin (0 < floor 3)" in line
    assert "2 un-triaged armable issue(s)" in line
    assert "[5, 10]" in line
    for gating_label in sorted(hb.ARMABLE_GATING_LABELS):
        assert gating_label in line
    assert hb.ARMED_LABEL in line


def test_check_armable_backlog_agent_label_counts_active_never_armable(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    issues = [_issue(7, ("agent:in-progress",))]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=None, blocked_err="")
    assert not report.anomaly
    line = report.lines[0]
    assert "genuinely empty" in line
    assert "armable=0" in line
    assert "active=1" in line


@pytest.mark.parametrize(
    "gating_label",
    [
        "blocked",
        "needs-design",
        "human-action",
        "question",
        "wontfix",
        "duplicate",
        "invalid",
    ],
)
def test_check_armable_backlog_gating_label_counts_gated_never_armable(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path, gating_label: str
) -> None:
    assert gating_label in hb.ARMABLE_GATING_LABELS
    repo = _make_repo(hb, tmp_path)
    issues = [_issue(7, (gating_label,))]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=None, blocked_err="")
    assert not report.anomaly
    line = report.lines[0]
    assert "genuinely empty" in line
    assert "armable=0" in line
    assert "gated=1" in line


def test_check_armable_backlog_blocked_number_counts_gated_never_armable(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    issues = [_issue(7)]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers={7}, blocked_err="")
    assert not report.anomaly
    line = report.lines[0]
    assert "genuinely empty" in line
    assert "armable=0" in line
    assert "gated=1" in line


def test_check_armable_backlog_anomaly_when_gh_fails(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (False, None, "gh: rate limited"))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=None, blocked_err="")
    assert report.anomaly
    assert "gh: rate limited" in report.lines[0]


def test_check_armable_backlog_preview_truncation(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    total_armable = hb.ARMABLE_PREVIEW_LIMIT + 2
    issues = [_issue(n) for n in range(1, total_armable + 1)]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=None, blocked_err="")
    assert report.anomaly
    line = report.lines[0]
    assert f"{total_armable} un-triaged armable issue(s)" in line
    expected_preview = list(range(1, hb.ARMABLE_PREVIEW_LIMIT + 1))
    assert str(expected_preview) in line
    assert "(+2 more)" in line


def test_check_armable_backlog_blocked_err_caveat_on_ok_line(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    issues = [
        _issue(1, ("automated-ready",)),
        _issue(2, ("automated-ready",)),
        _issue(3, ("automated-ready",)),
    ]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(
        report,
        repo,
        blocked_numbers=None,
        blocked_err="charlie fleet status --json timed out",
    )
    assert not report.anomaly
    assert "plenty armed" in report.lines[0]
    assert (
        "(blocked-issue lookup degraded: charlie fleet status --json timed out)" in report.lines[0]
    )


def test_check_armable_backlog_blocked_err_caveat_on_anomaly_line(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    issues = [_issue(10), _issue(5)]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(
        report,
        repo,
        blocked_numbers=None,
        blocked_err="blocked-issue lookup failed",
    )
    assert report.anomaly
    assert "(blocked-issue lookup degraded: blocked-issue lookup failed)" in report.lines[0]


def test_check_armable_backlog_mutation_arming_issue_clears_anomaly(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    issues = [_issue(10)]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report_before = hb.Report()
    hb.check_armable_backlog(report_before, repo, blocked_numbers=None, blocked_err="")
    assert report_before.anomaly

    armed_issues = [_issue(10, ("automated-ready",))]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, armed_issues, ""))
    report_after = hb.Report()
    hb.check_armable_backlog(report_after, repo, blocked_numbers=None, blocked_err="")
    assert not report_after.anomaly
    assert "genuinely empty" in report_after.lines[0]
    assert "armable=0" in report_after.lines[0]


def _issue_with_body(number: int, body: str, labels: tuple[str, ...] = ()) -> dict[str, Any]:
    return {**_issue(number, labels), "body": body}


def _self_repo(hb: ModuleType, tmp_path: Path) -> Any:
    return hb.RepoInfo(
        slug="owner/repo",
        repo_root=Path(hb.__file__).resolve().parent.parent,
        state_dir=tmp_path / "state",
        config_path=tmp_path / "orchestrator.config.yaml",
    )


_REGISTRY_REMOVAL_ISSUES = [entry.removal_issue for entry in DEPRECATED_CONFIG_KEYS]

_RETIRED_REMOVAL_ISSUES = (1977,) + (1979,) * 8


def test_check_armable_backlog_body_blocked_by_open_issue_is_not_armable(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    issues = [
        _issue_with_body(10, "Some work.\n\nBlocked by #11"),
        _issue_with_body(11, "The blocker itself.", ("needs-design",)),
    ]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=set(), blocked_err="")
    assert not report.anomaly
    assert "armable=0" in report.lines[0]
    assert "gated=2" in report.lines[0]


def test_check_armable_backlog_body_blocker_closed_stays_armable(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    issues = [_issue_with_body(10, "Blocked by #999")]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=set(), blocked_err="")
    assert report.anomaly
    assert "[10]" in report.lines[0]


@pytest.mark.parametrize("removal_issue", [*_REGISTRY_REMOVAL_ISSUES, *_RETIRED_REMOVAL_ISSUES])
def test_check_armable_backlog_unarmed_removal_issue_is_not_armable(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path, removal_issue: int
) -> None:
    repo = _self_repo(hb, tmp_path)
    issues = [_issue_with_body(removal_issue, "Do not label this issue by hand.")]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=set(), blocked_err="")
    if removal_issue in _REGISTRY_REMOVAL_ISSUES:
        assert not report.anomaly
        assert "armable=0" in report.lines[0]
        assert "gated=1" in report.lines[0]
    else:
        assert report.anomaly
        assert "armable=1" in report.lines[0]
        assert "gated=0" in report.lines[0]


@pytest.mark.parametrize("removal_issue", [*_REGISTRY_REMOVAL_ISSUES, *_RETIRED_REMOVAL_ISSUES])
def test_check_armable_backlog_armed_removal_issue_counts_as_runway(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path, removal_issue: int
) -> None:
    repo = _self_repo(hb, tmp_path)
    issues = [_issue_with_body(removal_issue, "", ("automated-ready",))]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=set(), blocked_err="")
    assert not report.anomaly
    assert "runway=1" in report.lines[0]


def test_check_armable_backlog_sweep_gate_reads_registry_not_shape(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    entry = DeprecatedConfigKey(
        section="dispatch", key="synthetic", replacement=None, removal_issue=4242
    )
    monkeypatch.setattr(hb._armable_gate, "DEPRECATED_CONFIG_KEYS", (entry,))
    repo = _self_repo(hb, tmp_path)
    issues = [_issue_with_body(4242, "")]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=set(), blocked_err="")
    assert not report.anomaly
    assert "armable=0" in report.lines[0]
    assert "gated=1" in report.lines[0]


def test_check_armable_backlog_sweep_gate_ignores_sibling_repos(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    repo = _make_repo(hb, tmp_path)
    numbers = _REGISTRY_REMOVAL_ISSUES or [4242]
    issues = [_issue_with_body(n, "") for n in numbers]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=set(), blocked_err="")
    assert report.anomaly
    assert f"armable={len(numbers)}" in report.lines[0]


def test_check_armable_backlog_degraded_imports_caveat_on_verdict(
    hb: ModuleType, monkeypatch: Any, tmp_path: Path
) -> None:
    monkeypatch.setattr(hb._armable_gate, "parse_blockers", None)
    monkeypatch.setattr(hb._armable_gate, "DEPRECATED_CONFIG_KEYS", None)
    repo = _self_repo(hb, tmp_path)
    issues = [_issue_with_body(10, "Blocked by #11"), _issue_with_body(11, "")]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, issues, ""))
    report = hb.Report()
    hb.check_armable_backlog(report, repo, blocked_numbers=set(), blocked_err="")
    assert report.anomaly
    assert "body-blocker gate degraded" in report.lines[0]
    assert "sweep-registry gate degraded" in report.lines[0]

    armed = [_issue(n, ("automated-ready",)) for n in (1, 2, 3)]
    _gh_dispatch(monkeypatch, hb, lambda args, cwd: (True, armed, ""))
    ok_report = hb.Report()
    hb.check_armable_backlog(ok_report, repo, blocked_numbers=set(), blocked_err="")
    assert not ok_report.anomaly
    assert "body-blocker gate degraded" in ok_report.lines[0]
    assert "sweep-registry gate degraded" in ok_report.lines[0]
