from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from charlie_work import role_chain, role_quota_ledger, role_selection
from charlie_work.config import ConfigError, WorkerRoleConfig, build_config_from_data
from charlie_work.failure_classifier import classify_failure
from charlie_work.instrumentation import query_events
from charlie_work.role_chain import RoleEntry
from charlie_work.role_selection import emit_fallback_selected, select_role_entry
from charlie_work.write_gate import WriteGate

NOW = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)


def _z(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def test_default_roles_have_length_one_chains() -> None:
    config = build_config_from_data({})
    assert config.worker.fallbacks == ()
    assert config.reviewer.fallbacks == ()
    assert config.worker.chain == (RoleEntry(config.worker.harness, config.worker.model),)
    assert len(config.reviewer.chain) == 1


def test_fallbacks_parse_into_frozen_entries_in_order() -> None:
    config = build_config_from_data(
        {
            "worker": {
                "harness": "devin-shell",
                "model": "swe-2",
                "fallbacks": [
                    {"harness": "claude-code", "model": "claude-sonnet-5-5"},
                    {"harness": "devin-shell", "model": "swe-1-6"},
                ],
            },
            "reviewer": {
                "harness": "claude-code",
                "model": "claude-opus-5-5",
                "fallbacks": [{"harness": "devin-shell", "model": "swe-2", "effort": "high"}],
            },
        }
    )
    assert [e.key for e in config.worker.chain] == [
        ("devin-shell", "swe-2"),
        ("claude-code", "claude-sonnet-5-5"),
        ("devin-shell", "swe-1-6"),
    ]
    assert config.reviewer.chain[1] == RoleEntry("devin-shell", "swe-2", "high")
    with pytest.raises(AttributeError):
        config.worker.fallbacks[0].model = "x"  # type: ignore[misc]


@pytest.mark.parametrize(
    ("section", "fallbacks", "match"),
    [
        pytest.param(
            "worker",
            [{"harness": "not-a-harness", "model": "m"}],
            r"^worker\.fallbacks\[0\]\.harness: expected one of ",
            id="worker-fallbacks0-harness",
        ),
        pytest.param(
            "reviewer",
            [{"harness": "manual", "model": "m"}],
            r"^reviewer\.fallbacks\[0\]\.harness: expected one of ",
            id="reviewer-fallbacks1-harness",
        ),
        pytest.param(
            "worker",
            [{"harness": "devin-shell", "model": "swe-2"}],
            r"^worker\.fallbacks\[0\]: expected a \(harness, model\) pair not already in",
            id="worker-fallbacks2-duplicate",
        ),
        pytest.param(
            "worker",
            [
                {"harness": "claude-code", "model": "a"},
                {"harness": "claude-code", "model": "a"},
            ],
            r"^worker\.fallbacks\[1\]: expected a \(harness, model\) pair not already in",
            id="worker-fallbacks3-duplicate",
        ),
        pytest.param(
            "worker",
            [{"harness": "claude-code", "model": str(i)} for i in range(4)],
            r"^worker\.fallbacks: expected at most 3 entries, got 4 entries$",
            id="worker-fallbacks4-at most 3",
        ),
        pytest.param(
            "worker",
            {"harness": "claude-code"},
            r"^worker\.fallbacks: expected list of mappings, got ",
            id="worker-fallbacks5-must be a list",
        ),
        pytest.param(
            "worker",
            ["claude-code"],
            r"^worker\.fallbacks\[0\]: expected mapping, got 'claude-code'",
            id="worker-fallbacks6-must be a mapping",
        ),
        pytest.param(
            "worker",
            [{"harness": "claude-code", "effort": "high"}],
            r"^worker\.fallbacks\[0\]: expected known keys \(valid: harness, model\), "
            r"got unknown key\(s\) effort$",
            id="worker-fallbacks7-unknown key",
        ),
        pytest.param(
            "worker",
            [{"harness": "claude-code", "model": 5}],
            r"^worker\.fallbacks\[0\]\.model: expected string, got 5 \(int\)$",
            id="worker-fallbacks8-must be a string",
        ),
        pytest.param(
            "worker",
            [{"harness": "manual"}],
            r"^worker\.fallbacks\[0\]\.harness: expected a harness that records sessions",
            id="worker-fallbacks9-cannot be part of a role chain",
        ),
    ],
)
def test_bad_fallbacks_raise_config_error(section: str, fallbacks: object, match: str) -> None:
    primary = (
        {"harness": "devin-shell", "model": "swe-2"}
        if section == "worker"
        else {"harness": "claude-code", "model": "claude-opus-5-5"}
    )
    with pytest.raises(ConfigError, match=match):
        build_config_from_data({section: {**primary, "fallbacks": fallbacks}})


@pytest.mark.parametrize("section", ["worker", "reviewer"])
def test_null_fallbacks_normalize_to_an_empty_chain(section: str) -> None:
    role = getattr(build_config_from_data({section: {"fallbacks": None}}), section)
    assert role.fallbacks == ()
    assert len(role.chain) == 1


@pytest.mark.parametrize(
    ("section", "fallbacks"),
    [
        pytest.param("worker", 5, id="int"),
        pytest.param("worker", [{"harness": "bogus"}], id="malformed-list"),
        pytest.param("worker", None, id="null"),
        pytest.param("worker", [], id="empty"),
        pytest.param("reviewer", 5, id="reviewer-int"),
        pytest.param("reviewer", [{"harness": "bogus"}], id="reviewer-malformed-list"),
        pytest.param("reviewer", None, id="reviewer-null"),
        pytest.param("reviewer", [], id="reviewer-empty"),
    ],
)
def test_rescue_roles_reject_fallbacks(section: str, fallbacks: object) -> None:
    with pytest.raises(ConfigError, match=rf"^rescue\.{section}\.fallbacks: "):
        build_config_from_data({"rescue": {section: {"fallbacks": fallbacks}}})


def test_rescue_roles_keep_fallbacks_unparsed() -> None:
    raw = [{"harness": "not-a-harness"}]
    with pytest.raises(ConfigError, match=r"^rescue\.worker\.fallbacks: "):
        build_config_from_data({"rescue": {"worker": {"fallbacks": raw}}})


def test_rescue_roles_without_fallbacks_still_load() -> None:
    config = build_config_from_data(
        {
            "rescue": {
                "worker": {"harness": "claude-code", "model": "claude-opus-5-5"},
                "reviewer": {"harness": "devin", "model": "codex"},
                "enabled": True,
            }
        }
    )
    assert config.rescue.worker == WorkerRoleConfig(harness="claude-code", model="claude-opus-5-5")
    assert config.rescue.reviewer == WorkerRoleConfig(harness="devin", model="codex")


def test_reviewer_fallback_harness_must_be_review_capable() -> None:
    with pytest.raises(ConfigError, match=r"^reviewer\.fallbacks\[0\]\.harness: expected one of "):
        build_config_from_data({"reviewer": {"fallbacks": [{"harness": "command"}]}})


@pytest.mark.parametrize(
    ("raw", "match"),
    [
        pytest.param(
            {"worker": {"model": 5}},
            r"^worker\.model: expected string, got 5 \(int\)$",
            id="worker-int",
        ),
        pytest.param(
            {"reviewer": {"model": 5}},
            r"^reviewer\.model: expected string, got 5 \(int\)$",
            id="reviewer-int",
        ),
        pytest.param(
            {"worker": {"model": None}},
            r"^worker\.model: expected a value, got null$",
            id="worker-null",
        ),
        pytest.param(
            {"reviewer": {"model": None}},
            r"^reviewer\.model: expected a value, got null$",
            id="reviewer-null",
        ),
        pytest.param(
            {"rescue": {"worker": {"model": 5}}},
            r"^rescue\.worker\.model: expected string, got 5 \(int\)$",
            id="rescue-worker-int",
        ),
        pytest.param(
            {"rescue": {"reviewer": {"model": 5}}},
            r"^rescue\.reviewer\.model: expected string, got 5 \(int\)$",
            id="rescue-reviewer-int",
        ),
    ],
)
def test_non_string_role_model_rejected_at_build(raw: dict, match: str) -> None:
    with pytest.raises(ConfigError, match=match):
        build_config_from_data(raw)


def test_empty_string_worker_model_still_means_harness_default() -> None:
    config = build_config_from_data({"worker": {"model": ""}})
    assert config.worker.model == ""


def test_same_family_fallback_warns_but_loads(caplog: pytest.LogCaptureFixture) -> None:
    role_chain._WARNED.clear()
    with caplog.at_level(logging.WARNING, logger="charlie_work.role_chain"):
        config = build_config_from_data(
            {
                "worker": {
                    "harness": "devin-shell",
                    "model": "swe-2",
                    "fallbacks": [{"harness": "claude-code", "model": "claude-sonnet-5-5"}],
                },
                "reviewer": {"harness": "claude-code", "model": "claude-opus-5-5"},
            }
        )
    assert len(config.worker.chain) == 2
    assert any("anthropic-family" in r.getMessage() for r in caplog.records)


def test_cross_family_chains_do_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    role_chain._WARNED.clear()
    with caplog.at_level(logging.WARNING, logger="charlie_work.role_chain"):
        build_config_from_data(
            {
                "worker": {
                    "harness": "devin-shell",
                    "model": "swe-2",
                    "fallbacks": [{"harness": "devin-shell", "model": "swe-1-6"}],
                },
                "reviewer": {"harness": "claude-code", "model": "claude-opus-5-5"},
            }
        )
    assert not [r for r in caplog.records if "family" in r.getMessage()]


CHAIN = (
    RoleEntry("devin-shell", "swe-2"),
    RoleEntry("claude-code", "claude-sonnet-5-5"),
    RoleEntry("devin-shell", "swe-1-6"),
)


def test_select_empty_ledger_picks_primary() -> None:
    entry, skipped = select_role_entry(CHAIN, {}, NOW)
    assert entry == CHAIN[0]
    assert skipped == ()


def test_select_skips_restricted_entries_in_order() -> None:
    until = NOW + timedelta(hours=2)
    entry, skipped = select_role_entry(CHAIN, {CHAIN[0].key: until}, NOW)
    assert entry == CHAIN[1]
    assert [(s.index, s.entry, s.until) for s in skipped] == [(0, CHAIN[0], until)]

    entry, skipped = select_role_entry(CHAIN, {CHAIN[0].key: until, CHAIN[1].key: until}, NOW)
    assert entry == CHAIN[2]
    assert [s.index for s in skipped] == [0, 1]


def test_select_expired_restriction_returns_to_primary() -> None:
    entry, skipped = select_role_entry(CHAIN, {CHAIN[0].key: NOW}, NOW)
    assert entry == CHAIN[0]
    assert skipped == ()


def test_select_all_restricted_returns_none() -> None:
    later = NOW + timedelta(minutes=5)
    ledger = {e.key: later + timedelta(minutes=i) for i, e in enumerate(CHAIN)}
    entry, skipped = select_role_entry(CHAIN, ledger, NOW)
    assert entry is None
    assert len(skipped) == 3
    selection = role_selection.build_selection(CHAIN, ledger, NOW)
    assert selection.exhausted
    assert selection.earliest_until == later
    assert selection.report_fields()["chain_retry_at"] == _z(later)


def test_select_ignores_other_models_of_the_same_harness() -> None:
    entry, _ = select_role_entry(
        CHAIN, {("devin-shell", "some-other-model"): NOW + timedelta(hours=1)}, NOW
    )
    assert entry == CHAIN[0]


def test_length_one_chain_never_reads_the_ledger(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom() -> dict:
        raise AssertionError("length-1 chain must not read the ledger")

    monkeypatch.setattr(role_quota_ledger, "load_restrictions", _boom)
    selection = role_selection.select_for_launch((CHAIN[0],))
    assert selection.entry == CHAIN[0]
    assert selection.index == 0
    assert selection.chain_report_fields() == {}


QUOTA = {"reason": "quota_exhausted", "adapter_kind": "devin"}


def test_window_covered_for_a_quota_window_attributable_to_a_skipped_entry() -> None:
    until = NOW + timedelta(hours=2)
    selection = role_selection.build_selection(CHAIN, {CHAIN[0].key: until}, NOW)
    assert role_selection.window_covered(_z(until), selection, **QUOTA)
    assert role_selection.window_covered(
        _z(until - timedelta(hours=1)), selection, reason="rate_limited", adapter_kind="devin"
    )


@pytest.mark.parametrize(
    ("per_repo", "kwargs"),
    [
        pytest.param(None, QUOTA, id="no-window"),
        pytest.param(timedelta(hours=3), QUOTA, id="outlasts-the-skipped-restriction"),
        pytest.param(timedelta(hours=1), {"reason": None, "adapter_kind": None}, id="unstamped"),
        pytest.param(
            timedelta(hours=1), {"reason": None, "adapter_kind": "devin"}, id="operator-hold"
        ),
        pytest.param(
            timedelta(hours=1),
            {"reason": "provider_auth", "adapter_kind": "devin"},
            id="dead-credential",
        ),
        pytest.param(
            timedelta(hours=1),
            {"reason": "quota_exhausted", "adapter_kind": None},
            id="no-adapter",
        ),
        pytest.param(
            timedelta(hours=1),
            {"reason": "quota_exhausted", "adapter_kind": "claude-code"},
            id="adapter-of-no-skipped-entry",
        ),
    ],
)
def test_window_covered_refuses_windows_the_ledger_does_not_explain(
    per_repo: timedelta | None, kwargs: dict[str, str | None]
) -> None:
    until = NOW + timedelta(hours=2)
    selection = role_selection.build_selection(CHAIN, {CHAIN[0].key: until}, NOW)
    window = None if per_repo is None else _z(NOW + per_repo)
    assert not role_selection.window_covered(window, selection, **kwargs)


def test_window_covered_ignores_restrictions_on_entries_selection_did_not_skip() -> None:
    later_only = role_selection.build_selection(
        CHAIN, {CHAIN[2].key: NOW + timedelta(hours=9)}, NOW
    )
    assert later_only.skipped == ()
    window = _z(NOW + timedelta(hours=1))
    assert not role_selection.window_covered(window, later_only, **QUOTA)
    assert not role_selection.window_covered(
        window, later_only, reason="quota_exhausted", adapter_kind="devin"
    )


def test_window_covered_never_for_a_length_one_chain_or_an_exhausted_chain() -> None:
    until = NOW + timedelta(hours=2)
    single = role_selection.build_selection(CHAIN[:1], {}, NOW)
    assert not role_selection.window_covered(_z(until), single, **QUOTA)
    ledger = {e.key: until for e in CHAIN}
    exhausted = role_selection.build_selection(CHAIN, ledger, NOW)
    assert not role_selection.window_covered(_z(until), exhausted, **QUOTA)


SAME_ADAPTER = (
    RoleEntry("devin-shell", "swe-2-high"),
    RoleEntry("devin-shell", "gemini-flash"),
)


def test_stamped_window_from_a_later_entry_is_covered_after_recovery() -> None:
    b_until = NOW + timedelta(hours=2)
    selection = role_selection.build_selection(SAME_ADAPTER, {SAME_ADAPTER[1].key: b_until}, NOW)
    assert selection.entry == SAME_ADAPTER[0]
    assert selection.skipped == ()
    for window in (b_until, b_until - timedelta(minutes=30)):
        assert role_selection.window_covered(
            _z(window),
            selection,
            reason="quota_exhausted",
            adapter_kind="devin",
            harness="devin-shell",
            model="gemini-flash",
        )


def test_stamped_window_with_the_selected_entry_itself_still_blocks() -> None:
    until = NOW + timedelta(hours=2)
    selection = role_selection.build_selection(SAME_ADAPTER, {}, NOW)
    assert not role_selection.window_covered(
        _z(until),
        selection,
        reason="quota_exhausted",
        adapter_kind="devin",
        harness="devin-shell",
        model="swe-2-high",
    )


@pytest.mark.parametrize(
    ("ledger", "window_delta", "stamp"),
    [
        pytest.param(
            {}, timedelta(hours=1), ("devin-shell", "gemini-flash"), id="no-ledger-entry"
        ),
        pytest.param(
            {SAME_ADAPTER[1].key: NOW + timedelta(hours=1)},
            timedelta(hours=2),
            ("devin-shell", "gemini-flash"),
            id="outlasts-the-stamped-restriction",
        ),
        pytest.param(
            {SAME_ADAPTER[1].key: NOW - timedelta(minutes=1)},
            timedelta(hours=1),
            ("devin-shell", "gemini-flash"),
            id="expired-stamped-restriction",
        ),
    ],
)
def test_stamped_window_still_blocks_when_the_ledger_cannot_explain_it(
    ledger: dict, window_delta: timedelta, stamp: tuple[str, str]
) -> None:
    selection = role_selection.build_selection(SAME_ADAPTER, ledger, NOW)
    assert not role_selection.window_covered(
        _z(NOW + window_delta),
        selection,
        reason="quota_exhausted",
        adapter_kind="devin",
        harness=stamp[0],
        model=stamp[1],
    )


def test_window_stamp_on_a_different_adapter_still_blocks() -> None:
    until = NOW + timedelta(hours=2)
    selection = role_selection.build_selection(CHAIN, {CHAIN[2].key: until}, NOW)
    assert not role_selection.window_covered(
        _z(until - timedelta(hours=1)),
        selection,
        reason="quota_exhausted",
        adapter_kind="claude-code",
        harness="devin-shell",
        model="swe-1-6",
    )


@pytest.mark.parametrize(
    "stamp",
    [
        pytest.param({"harness": "devin-shell"}, id="harness-without-model"),
        pytest.param({"model": "gemini-flash"}, id="model-without-harness"),
        pytest.param({"harness": None, "model": None}, id="untagged"),
    ],
)
def test_an_incomplete_role_key_stamp_keeps_the_window_blocking(stamp: dict) -> None:
    until = NOW + timedelta(hours=2)
    selection = role_selection.build_selection(SAME_ADAPTER, {SAME_ADAPTER[1].key: until}, NOW)
    assert not role_selection.window_covered(
        _z(until),
        selection,
        reason="quota_exhausted",
        adapter_kind="devin",
        **stamp,
    )


def test_reviewer_window_covered_reads_the_role_key_stamp() -> None:
    until = NOW + timedelta(hours=2)
    selection = role_selection.build_selection(SAME_ADAPTER, {SAME_ADAPTER[1].key: until}, NOW)
    quota = {
        "throttled_until": _z(until),
        "reason": "quota_exhausted",
        "adapter_kind": "devin",
        "harness": "devin-shell",
        "model": "gemini-flash",
    }
    assert role_selection.reviewer_window_covered({"reviewer_quota": quota}, selection)
    quota["harness"] = "devin-shell"
    quota["model"] = "swe-2-high"
    assert not role_selection.reviewer_window_covered({"reviewer_quota": quota}, selection)


def test_ledger_path_is_in_the_fleet_dir(tmp_path: Path) -> None:
    assert role_quota_ledger.ledger_path() == tmp_path / "fleet" / "role_quota_ledger.json"


def test_ledger_records_monotonically_and_atomically(tmp_path: Path) -> None:
    later = NOW + timedelta(hours=3)
    earlier = NOW + timedelta(hours=1)
    assert role_quota_ledger.record_restriction(
        "devin-shell", "swe-2", later, reason="rate_limited", source="t"
    )
    assert not role_quota_ledger.record_restriction(
        "devin-shell", "swe-2", earlier, reason="rate_limited", source="t"
    )
    assert role_quota_ledger.load_restrictions() == {("devin-shell", "swe-2"): later}
    path = role_quota_ledger.ledger_path()
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == 1
    assert not list(path.parent.glob("*.tmp"))


def test_ledger_tolerates_a_corrupt_file() -> None:
    path = role_quota_ledger.ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert role_quota_ledger.load_restrictions() == {}
    assert role_quota_ledger.record_restriction(
        "claude-code", "m", NOW + timedelta(hours=1), reason="quota_exhausted", source="t"
    )


def test_ledger_escalates_backoff_on_consecutive_post_expiry_restrictions() -> None:
    key = ("opencode", "glm-free")
    restrictions = role_quota_ledger.load_restrictions

    t0 = NOW
    assert role_quota_ledger.record_restriction(
        *key, t0 + timedelta(minutes=15), reason="rate_limited", source="t", now=t0
    )
    assert restrictions()[key] == t0 + timedelta(minutes=15)

    t1 = t0 + timedelta(minutes=20)
    assert role_quota_ledger.record_restriction(
        *key, t1 + timedelta(minutes=15), reason="rate_limited", source="t", now=t1
    )
    assert restrictions()[key] == t1 + timedelta(minutes=30)

    t2 = t1 + timedelta(minutes=35)
    assert role_quota_ledger.record_restriction(
        *key, t2 + timedelta(minutes=15), reason="rate_limited", source="t", now=t2
    )
    assert restrictions()[key] == t2 + timedelta(minutes=60)

    t3 = t2 + timedelta(hours=4)
    assert role_quota_ledger.record_restriction(
        *key, t3 + timedelta(minutes=15), reason="rate_limited", source="t", now=t3
    )
    assert restrictions()[key] == t3 + timedelta(minutes=15)


def test_classified_death_records_only_stamped_throttle_kinds() -> None:
    until = _z(NOW + timedelta(hours=1))
    stamped = {role_quota_ledger.SESSION_ROLE_KEY: {"harness": "devin-shell", "model": "swe-2"}}
    assert not role_quota_ledger.record_classified_death({}, "rate_limited", until, source="t")
    assert not role_quota_ledger.record_classified_death(stamped, "stalled", until, source="t")
    assert not role_quota_ledger.record_classified_death(
        stamped, "provider_auth", until, source="t"
    )
    assert role_quota_ledger.load_restrictions() == {}
    assert role_quota_ledger.record_classified_death(stamped, "quota_exhausted", until, source="t")
    assert set(role_quota_ledger.load_restrictions()) == {("devin-shell", "swe-2")}


def test_an_unavailable_cloud_moves_the_chain_to_the_local_harness(tmp_path: Path) -> None:
    cloud = RoleEntry("claude-cloud", "claude-sonnet-5-5")
    local = RoleEntry("claude-code", "claude-sonnet-5-5")
    log = tmp_path / "issue-7.cloud.log"
    log.write_text("CLOUD_UNAVAILABLE: no cloud session was created (exit 1)\n", encoding="utf-8")
    kind, until = classify_failure(log, cloud_marker_detection=True, now=NOW)
    assert kind == "cloud_unavailable"
    stamped = {
        role_quota_ledger.SESSION_ROLE_KEY: {"harness": cloud.harness, "model": cloud.model}
    }

    assert role_quota_ledger.record_classified_death(stamped, kind, until, source="t")

    selection = role_selection.build_selection(
        (cloud, local), role_quota_ledger.load_restrictions(), NOW
    )
    assert selection.entry == local
    assert [skipped.entry for skipped in selection.skipped] == [cloud]
    state_file = tmp_path / "state.json"
    emit_fallback_selected(
        WriteGate(dry_run=False, state_path=state_file, repo="charlie-work"),
        role="worker",
        selection=selection,
        numbers=[7],
    )
    [event] = query_events(state_file, kind="role_fallback_selected")
    assert (event["payload"]["harness"], event["payload"]["model"]) == local.key
