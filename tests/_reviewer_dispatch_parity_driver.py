"""Driver for ``test_reviewer_dispatch_parity.py``: runs one scenario through both
Reviewer dispatchers -- ``dispatch_reviews`` (the PR path) and
``_local_dispatch_reviewers`` (the Local path) -- and flattens each outcome to
``path -> value`` for comparison.

Modelled on ``_verdict_parity_driver.py``; the claim projection reuses the
``CLAIM_KEYS`` census and the seeded-instant normalisation of
``_review_claim_sites_driver.py`` (same series). Per scenario the driver builds:

* a PR path app: ``FakeGitHub`` through ``_dispatch_reviews_app``, packets
  through ``_write_review_packet`` -- a PR numbered apart from its issue
  (PR 100 for issue 10 in slot ``a``, PR 200 for issue 20 in slot ``b``,
  PR 300 for issue 30 in slot ``c``);
* a Local path app: ``LocalFileGitHub`` over a scratch repo, built the way
  ``tests/test_local_review_dispatch_event_counts.py`` builds it, then
  ``app._local_review_packets()`` -- a record sharing its issue's number.

The same claim fields are seeded on the same slots on both paths, the same
``FakeReviewLauncher`` outcomes / ``FakeSessionCounter`` live-Reviewer count /
``FakeProcessProbe`` liveness are installed through the host ports, and
``OrchestratorApp._run_review_reap_sweeps`` is stubbed to the empty summary it
returns under ``dry_run`` for BOTH drives (the sweeps are one shared function;
stubbing isolates the dispatchers' own claim rules).

Outcomes are keyed by scenario slot, not by PR number: every PR/issue number
inside payloads and records is normalised to its slot name. ISO instants other
than the seeded ones (``SEED_INSTANTS``) normalise to ``"<now>"``.
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

import pytest

import _git_templates
from _local_lane_fixtures import (
    _git,
    _init_repo,
    _local_config,
    _make_branch,
    _parked_issue,
    new_repo_root,
)
from _review_claim_sites_driver import (
    CLAIM_KEYS,
    QUOTA_ERROR as QUOTA_ERROR,
    normalize_instants,
)
from _review_fixtures import (
    _dispatch_reviews_app,
    _fake_claude_worker_record,
    _write_review_packet,
)
from charlie_work import host as host_pkg
from charlie_work.config import OrchestratorConfig
from charlie_work.host.fakes import (
    FakeClock,
    FakeProcessProbe,
    FakeReviewLauncher,
    FakeSessionCounter,
)
from charlie_work.instrumentation import query_events
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, save_state, state_lock
from charlie_work.workflow import OrchestratorApp

# ---------------------------------------------------------------------------
# Slots and numbering
# ---------------------------------------------------------------------------

SLOTS = ("a", "b", "c")
# PR path numbers a PR apart from its issue; a Local record shares its issue's.
SLOT_PR = {"a": 100, "b": 200, "c": 300}
SLOT_ISSUE = {"a": 10, "b": 20, "c": 30}
SLOT_BRANCH = {"a": "agent/issue-10-x", "b": "agent/issue-20-x", "c": "agent/issue-30-x"}
SLOT_HEAD = {"a": "sha-100", "b": "sha-200", "c": "sha-300"}
_NUMBER_TO_SLOT = {100: "a", 200: "b", 300: "c", 10: "a", 20: "b", 30: "c"}
_STR_NUMBER_TO_SLOT = {"100": "a", "200": "b", "300": "c", "10": "a", "20": "b", "30": "c"}

FROZEN_NOW = datetime(2026, 2, 3, 12, 0, tzinfo=UTC)
# Seed instants, derived from FROZEN_NOW: ``fresh`` inside every timeout,
# ``stale`` past the 5-minute stale-claim timeout, ``backstop`` past the
# 15-minute dead-dispatched-claim backstop.
INSTANT_FRESH = "2026-02-03T11:59:00Z"
INSTANT_STALE = "2026-02-03T11:54:00Z"
INSTANT_BACKSTOP = "2026-02-03T11:44:00Z"
SEED_INSTANTS = frozenset({INSTANT_FRESH, INSTANT_STALE, INSTANT_BACKSTOP})
SEED_HEAD = "seed-head"


class _Missing:
    def __repr__(self) -> str:
        return "<missing>"


MISSING = _Missing()


# ---------------------------------------------------------------------------
# Scenario
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlotSpec:
    """One slot's seed. ``fields`` are claim/record fields written verbatim on
    both paths (``None`` values are written; use ``drop`` to remove a key).
    ``issue_status``/``issue_fields`` seed the issue entry; ``prompt=False``
    deletes the packet's ``review-prompt.md`` after the packet exists."""

    fields: tuple[tuple[str, Any], ...] = ()
    drop: tuple[str, ...] = ()
    issue_status: str | None = None
    issue_fields: tuple[tuple[str, Any], ...] = ()
    prompt: bool = True

    def field_dict(self) -> dict[str, Any]:
        return dict(self.fields)


@dataclass(frozen=True)
class Scenario:
    name: str
    # slot name -> SlotSpec; slots not named are not seeded at all.
    slots: tuple[tuple[str, SlotSpec], ...] = (("a", SlotSpec()),)
    # review_dispatch config overrides applied to BOTH paths.
    config: tuple[tuple[str, Any], ...] = ()
    # FakeReviewLauncher outcomes, consumed in launch order on each path.
    launcher: tuple[Any, ...] = ()
    live_reviews: int = 0
    # pids the probe reports alive (start time 1.0).
    alive_pids: tuple[int, ...] = ()
    # (path, value) pairs asserted on BOTH outcomes.
    expect: tuple[tuple[str, Any], ...] = ()
    # pairs asserted on one path only, for scenarios whose named behaviour is
    # the difference a declared row exempts.
    expect_remote: tuple[tuple[str, Any], ...] = ()
    expect_local: tuple[tuple[str, Any], ...] = ()

    def slot_map(self) -> dict[str, SlotSpec]:
        return dict(self.slots)


@dataclass(frozen=True)
class Diff:
    scenario: str
    path: str
    remote: Any  # the PR path (dispatch_reviews)
    local: Any  # the Local path (_local_dispatch_reviewers)

    def __str__(self) -> str:
        return (
            f"[{self.scenario}] {self.path}: "
            f"dispatch_reviews={self.remote!r} _local_dispatch_reviewers={self.local!r}"
        )


# ---------------------------------------------------------------------------
# Number/timestamp normalisation
# ---------------------------------------------------------------------------

_SCALAR_KEYS = {"pr_number", "issue_number", "pr", "issue", "number"}
_LIST_KEYS = {"pr_numbers", "launched", "failed"}


def _normalise_numbers(value: Any, *, key: str | None = None) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, item in value.items():
            new_key = _STR_NUMBER_TO_SLOT.get(k, k) if isinstance(k, str) else k
            out[new_key] = _normalise_numbers(item, key=str(k))
        return out
    if isinstance(value, (list, tuple)):
        items = [_normalise_numbers(item) for item in value]
        if key in _LIST_KEYS:
            items = [_NUMBER_TO_SLOT.get(item, item) for item in items]
        return type(value)(items)
    if key in _SCALAR_KEYS and isinstance(value, int):
        return _NUMBER_TO_SLOT.get(value, value)
    return value


def _normalise(value: Any, seeded: Iterable[str]) -> Any:
    return _normalise_numbers(normalize_instants(value, seeded))


# ---------------------------------------------------------------------------
# Sweep stub
# ---------------------------------------------------------------------------


def _empty_sweep_summary() -> dict[str, Any]:
    """Byte-identical to what ``_run_review_reap_sweeps`` returns under dry_run."""
    return {
        "verdict_result": {"recorded": [], "missed": []},
        "reconciled_verdicts": [],
        "stalled": [],
        "reaped_checkouts": [],
        "orphaned_checkouts": [],
    }


def _stub_sweeps(_self: Any, _resolved_now: Any) -> dict[str, Any]:
    return _empty_sweep_summary()


# ---------------------------------------------------------------------------
# Shared seeding
# ---------------------------------------------------------------------------


# The claim-field base every seeded slot starts from on BOTH paths. The Local
# packet build pre-writes several of these (attempt count 0, streaks, the
# packet head); writing them explicitly here keeps the two records comparable
# before the call, so any projection difference is the dispatchers' own work.
def _base_fields(issue_number: int) -> dict[str, Any]:
    return {
        "number": 0,  # overwritten per path below; wrong on purpose is never read
        "issue_number": issue_number,
        "status": "reviewing",
        "review_dispatch_attempt_count": 0,
        "review_dispatch_attempt_last_head": SEED_HEAD,
        "review_turn_limit_miss_streak": 0,
        "review_log_unreadable_streak": 0,
        "review_api_error_streak": 0,
    }


def _seed_record(
    app: OrchestratorApp,
    record_number: int,
    issue_number: int,
    spec: SlotSpec,
) -> None:
    fields = _base_fields(issue_number)
    fields["number"] = record_number
    fields.update(spec.field_dict())
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        record = {**state["prs"].get(str(record_number), {}), **fields}
        for key in spec.drop:
            record.pop(key, None)
        state["prs"][str(record_number)] = record
        issue_key = str(issue_number)
        issue = {
            "number": issue_number,
            "title": "Test issue",
            "status": "reviewing",
            "branch_name": SLOT_BRANCH_BY_ISSUE.get(issue_number, "agent/issue-x"),
            **state["issues"].get(issue_key, {}),
        }
        if spec.issue_status is not None:
            issue["status"] = spec.issue_status
        issue.update(dict(spec.issue_fields))
        state["issues"][issue_key] = issue
        save_state(app.paths.state_file, state)


SLOT_BRANCH_BY_ISSUE = {10: SLOT_BRANCH["a"], 20: SLOT_BRANCH["b"], 30: SLOT_BRANCH["c"]}


def _successful_launch(_harness: str, kwargs: dict[str, Any]) -> Any:
    return _fake_claude_worker_record(int(kwargs["pr_number"]), str(kwargs.get("branch") or ""))


# ---------------------------------------------------------------------------
# PR path
# ---------------------------------------------------------------------------


def _remote_pr(slot: str) -> dict[str, Any]:
    number = SLOT_PR[slot]
    issue = SLOT_ISSUE[slot]
    return {
        "number": number,
        "title": f"Fix #{issue}",
        "url": f"https://example.test/pull/{number}",
        "headRefName": SLOT_BRANCH[slot],
        "baseRefName": "main",
        "headRefOid": SLOT_HEAD[slot],
        "mergeStateStatus": "CLEAN",
        "body": f"Closes #{issue}",
        "labels": [],
        "isCrossRepository": False,
        "state": "OPEN",
    }


def _remote_app(root: Path, scenario: Scenario) -> OrchestratorApp:
    slots = scenario.slot_map()
    prs = [_remote_pr(slot) for slot in slots]
    app = _dispatch_reviews_app(root, prs=prs)
    overrides = dict(scenario.config)
    if overrides:
        app.config = _replace_review_dispatch(app.config, overrides)
    for slot in slots:
        spec = slots[slot]
        _write_review_packet(app.repo_root, SLOT_PR[slot], SLOT_HEAD[slot])
        if not spec.prompt:
            prompt = app.paths.prs / f"pr-{SLOT_PR[slot]}" / "review-prompt.md"
            prompt.unlink()
    return app


def _replace_review_dispatch(config: OrchestratorConfig, overrides: dict[str, Any]) -> Any:
    from dataclasses import replace

    rd = config.review_dispatch
    for key, value in overrides.items():
        rd = replace(rd, **{key: value})
    return replace(config, review_dispatch=rd)


def _run_remote(scenario: Scenario, root: Path) -> dict[str, Any]:
    slots = scenario.slot_map()
    app = _remote_app(root, scenario)
    for slot, spec in slots.items():
        _seed_record(app, SLOT_PR[slot], SLOT_ISSUE[slot], spec)
    events_before = len(query_events(app.paths.state_file))
    result = app.dispatch_reviews(now=FROZEN_NOW)
    events = query_events(app.paths.state_file)[events_before:]
    # ``launched`` is not part of the PR-path CommandResult; the review_dispatch
    # event payload is written in the same settle lock from the same list.
    launched: list[int] = []
    for event in events:
        if event["kind"] == "review_dispatch":
            launched = list((event.get("payload") or {}).get("launched") or [])
    return _collect(
        app=app,
        scenario=scenario,
        events_before=events_before,
        result_launched=launched,
        result_failed=[x["pr"] for x in result.data.get("failed", [])],
        result_escalated_skipped=list(result.data.get("escalated_skipped", [])),
        record_number=SLOT_PR,
    )


# ---------------------------------------------------------------------------
# Local path
# ---------------------------------------------------------------------------


_REPO_TEMPLATES: dict[Any, Path] = {}


def _repo_template() -> Path:
    """One scratch repo (every slot's branch committed) per process/environment."""
    if not _git_templates.reuse_enabled():
        return _make_lane_repo()
    key = _git_templates.env_fingerprint()
    root = _REPO_TEMPLATES.get(key)
    if root is None:
        root = _REPO_TEMPLATES[key] = _make_lane_repo()
    return root


def _make_lane_repo() -> Path:
    root = new_repo_root()
    _init_repo(root)
    for slot in SLOTS:
        _make_branch(root, SLOT_BRANCH[slot], f"f{SLOT_ISSUE[slot]}.py", f"x = {slot}\n")
        _git(root, "checkout", "main")
    return root


def _fresh_lane_repo() -> Path:
    template = _repo_template()
    root = new_repo_root()
    shutil.copytree(template, root, dirs_exist_ok=True)
    return root


def _local_app(repo: Path, scenario: Scenario, fleet_dir: Path) -> OrchestratorApp:
    issues_dir = repo / "docs" / "issues"
    config = _local_config(repo, issues_dir, review_dispatch=dict(scenario.config))
    gh = LocalFileGitHub(repo_root=repo, issues_dir=issues_dir)
    paths = runtime_paths(repo, config.runtime.state_dir)
    app = OrchestratorApp(repo, paths, config, gh, fleet_dir_override=str(fleet_dir))
    slots = scenario.slot_map()
    for slot in slots:
        _parked_issue(app, issues_dir, SLOT_ISSUE[slot], SLOT_BRANCH[slot])
    app._local_review_packets()
    for slot, spec in slots.items():
        if not spec.prompt:
            prompt = app.paths.prs / f"pr-{SLOT_ISSUE[slot]}" / "review-prompt.md"
            if prompt.exists():
                prompt.unlink()
    return app


def _run_local(scenario: Scenario, fleet_dir: Path) -> dict[str, Any]:
    repo = _fresh_lane_repo()
    slots = scenario.slot_map()
    app = _local_app(repo, scenario, fleet_dir)
    for slot, spec in slots.items():
        _seed_record(app, SLOT_ISSUE[slot], SLOT_ISSUE[slot], spec)
    events_before = len(query_events(app.paths.state_file))
    result = app._local_dispatch_reviewers(now=FROZEN_NOW)
    return _collect(
        app=app,
        scenario=scenario,
        events_before=events_before,
        result_launched=[x["pr"] for x in result.get("launched", [])],
        result_failed=[x["pr"] for x in result.get("failed", [])],
        result_escalated_skipped=list(result.get("escalated_skipped", [])),
        record_number=SLOT_ISSUE,
    )


# ---------------------------------------------------------------------------
# Outcome collection
# ---------------------------------------------------------------------------

_ESCALATION_KEYS = ("status", "escalation_reason", "escalation_reasons_seen")
_ISSUE_KEYS = ("status", "escalation_reason", "reason_class", "escalation_reasons_seen")


def _flatten(prefix: str, value: Any, out: dict[str, Any]) -> None:
    if isinstance(value, dict):
        if not value:
            out[prefix] = {}
        for key, item in value.items():
            _flatten(f"{prefix}.{key}" if prefix else str(key), item, out)
    else:
        out[prefix] = value


def _collect(
    *,
    app: OrchestratorApp,
    scenario: Scenario,
    events_before: int,
    result_launched: list[int],
    result_failed: list[int],
    result_escalated_skipped: list[int],
    record_number: dict[str, int],
) -> dict[str, Any]:
    slots = scenario.slot_map()
    state = load_state(app.paths.state_file)
    out: dict[str, Any] = {}
    for slot in slots:
        number = record_number[slot]
        record = dict(state["prs"].get(str(number)) or {})
        projection = {
            key: record.get(key, MISSING) for key in (*CLAIM_KEYS, *_ESCALATION_KEYS[1:])
        }
        # ``status`` is in CLAIM_KEYS already; escalation_reason/reasons_seen are not.
        for key, value in projection.items():
            if isinstance(value, int) and key in ("number", "issue_number"):
                value = _NUMBER_TO_SLOT.get(value, value)
            out[f"slots.{slot}.claim.{key}"] = _normalise(value, SEED_INSTANTS)
        issue = dict(state["issues"].get(str(SLOT_ISSUE[slot])) or {})
        for key in _ISSUE_KEYS:
            out[f"slots.{slot}.issue.{key}"] = _normalise(issue.get(key, MISSING), SEED_INSTANTS)
    out["launched"] = tuple(sorted(_NUMBER_TO_SLOT.get(n, n) for n in result_launched))
    out["failed"] = tuple(sorted(_NUMBER_TO_SLOT.get(n, n) for n in result_failed))
    out["escalated_skipped"] = tuple(
        sorted(_NUMBER_TO_SLOT.get(n, n) for n in result_escalated_skipped)
    )

    events = query_events(app.paths.state_file)[events_before:]
    seen: dict[str, int] = {}
    kinds: list[str] = []
    for event in events:
        kind = str(event["kind"])
        kinds.append(kind)
        index = seen.get(kind, 0)
        seen[kind] = index + 1
        base = f"events.{kind}#{index}"
        out[f"{base}.level"] = event.get("level")
        payload = dict(event.get("payload") or {})
        # ``launched``/``failed`` inside the dispatch events echo the outcome
        # keys of the same name one-for-one; keeping them would force every
        # behavioural row to exempt its own echo without covering anything the
        # outcome keys do not already cover.
        payload.pop("launched", None)
        payload.pop("failed", None)
        if kind == "lifecycle_transition":
            # ``from_state`` is read back out of the events.db lifecycle
            # history, which the two fixtures build differently (a parked
            # local issue transitions on the way in; the PR path fixture does
            # not) -- transport, not dispatcher behaviour. ``to_state`` and
            # ``cause`` are the transition the pass itself chose and stay in.
            payload.pop("from_state", None)
        _flatten(
            f"{base}.payload",
            _normalise(payload, SEED_INSTANTS),
            out,
        )
    out["events.order"] = tuple(kinds)

    quota = state.get("reviewer_quota")
    if quota is None:
        out["reviewer_quota"] = MISSING
    else:
        _flatten("reviewer_quota", _normalise(dict(quota), SEED_INSTANTS), out)
    return out


def _diffs(scenario: str, remote: dict[str, Any], local: dict[str, Any]) -> list[Diff]:
    out: list[Diff] = []
    for path in sorted(set(remote) | set(local)):
        left = remote.get(path, MISSING)
        right = local.get(path, MISSING)
        if left != right:
            out.append(Diff(scenario, path, left, right))
    return out


# ---------------------------------------------------------------------------
# The drive
# ---------------------------------------------------------------------------


def _install_host(patch: pytest.MonkeyPatch, scenario: Scenario) -> None:
    import dataclasses

    # Never the empty-outcomes default: it builds its success record through
    # ``error_record``, and that constructor emits a ``launch_failed`` event as
    # a side effect (issue #2246 seam) even though the launch then succeeds.
    outcomes = list(scenario.launcher) or [_successful_launch]
    ports = dataclasses.replace(
        host_pkg.current(),
        clock=FakeClock(FROZEN_NOW),
        probe=FakeProcessProbe({pid: 1.0 for pid in scenario.alive_pids}),
        sessions=FakeSessionCounter(reviews=scenario.live_reviews),
        launch=FakeReviewLauncher(outcomes),
    )
    patch.setattr(host_pkg, "_ACTIVE", ports)


def run_both(scenario: Scenario) -> tuple[dict[str, Any], dict[str, Any]]:
    """The scenario through ``dispatch_reviews`` and ``_local_dispatch_reviewers``."""
    scratch = Path(tempfile.mkdtemp(prefix="cw-dispatch-parity-"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(OrchestratorApp, "_run_review_reap_sweeps", _stub_sweeps)
        _install_host(patch, scenario)
        # The fleet-scoped quota ledger is keyed on CHARLIE_WORK_FLEET_DIR. A
        # quota scenario writes a restriction on the first drive that would
        # exhaust the chain on the second, so each path drives against its own
        # ledger.
        patch.setenv("CHARLIE_WORK_FLEET_DIR", str(scratch / "fleet-remote"))
        remote = _run_remote(scenario, scratch / "remote")
        patch.setenv("CHARLIE_WORK_FLEET_DIR", str(scratch / "fleet-local"))
        local = _run_local(scenario, scratch / "fleet-local")
    return remote, local
