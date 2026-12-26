"""The quota ledger is fleet-wide, so a remote harness's entry is keyed per cloud task.

Every repo's ``claude-cloud`` entry would otherwise share one ``(harness, model)``
key, and one repo's revoked token or fire cap would restrict cloud for all of
them. The model slot of a remote entry's key holds a short hash of the repo's
task instead; the same key is used when a launch is stamped, when the ledger is
read for selection, and when a window is attributed.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from charlie_work import model_tier, role_chain, role_quota_ledger, role_selection
from charlie_work.cloud_config import CloudConfig
from charlie_work.config import OrchestratorConfig, WorkerRoleConfig
from charlie_work.harnesses import HARNESS_REGISTRY, HarnessCapabilities
from charlie_work.role_chain import RoleEntry

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
CLOUD = RoleEntry("claude-cloud", "claude-sonnet-5-5")
LOCAL = RoleEntry("claude-code", "claude-sonnet-5-5")
TASK_A = "trigger-a-placeholder"
TASK_B = "trigger-b-placeholder"


def _config(trigger_id: str, *chain: RoleEntry) -> OrchestratorConfig:
    primary, *fallbacks = chain or (CLOUD, LOCAL)
    return OrchestratorConfig(
        worker=WorkerRoleConfig(
            harness=primary.harness, model=primary.model, fallbacks=tuple(fallbacks)
        ),
        cloud=CloudConfig(
            trigger_id=trigger_id,
            fire_token_env="TOKEN_ENV_PLACEHOLDER",
            launch_prefix=("wrapper-placeholder", "run", "TOKEN_ENV_PLACEHOLDER", "--"),
        ),
    )


def _select(config: OrchestratorConfig, now: datetime = NOW) -> role_selection.RoleSelection:
    return role_selection.select_for_config(config.worker.chain, config, now=now)


def _launch_and_die(tmp_path: Path, config: OrchestratorConfig, *, until: datetime) -> None:
    """Launch on the repo's selected entry, then classify the session as cloud_unavailable."""
    sessions = tmp_path / "sessions"
    selection = _select(config)
    sidecar = role_quota_ledger.sidecar_path_for(sessions, selection.entry.harness, 7)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text("{}", encoding="utf-8")
    assert role_selection.stamp_launch(sessions, 7, "worker", selection)
    payload = json.loads(sidecar.read_text(encoding="utf-8"))
    assert role_quota_ledger.record_classified_death(
        payload,
        "cloud_unavailable",
        until.isoformat().replace("+00:00", "Z"),
        source="test",
    )


# --- the key function ------------------------------------------------------------------


def test_a_remote_entry_is_keyed_by_a_hash_of_its_task() -> None:
    harness, model = role_chain.ledger_key(CLOUD, _config(TASK_A))

    assert harness == "claude-cloud"
    assert model == "task:" + hashlib.sha256(TASK_A.encode("utf-8")).hexdigest()[:12]


def test_the_key_does_not_carry_the_task_id() -> None:
    assert TASK_A not in "".join(role_chain.ledger_key(CLOUD, _config(TASK_A)))


def test_tasks_differ_and_one_task_is_stable() -> None:
    assert role_chain.ledger_key(CLOUD, _config(TASK_A)) != role_chain.ledger_key(
        CLOUD, _config(TASK_B)
    )
    assert role_chain.ledger_key(CLOUD, _config(TASK_A)) == role_chain.ledger_key(
        CLOUD, _config(f" {TASK_A} ")
    )


def test_the_model_of_a_remote_entry_does_not_change_its_key() -> None:
    other = RoleEntry("claude-cloud", "claude-opus-5-5")
    assert role_chain.ledger_key(other, _config(TASK_A)) == role_chain.ledger_key(
        CLOUD, _config(TASK_A)
    )


def test_a_local_entry_keeps_its_harness_and_model() -> None:
    assert role_chain.ledger_key(LOCAL, _config(TASK_A)) == LOCAL.key


def test_remoteness_is_read_from_the_registry_not_from_a_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        HARNESS_REGISTRY,
        "elsewhere",
        HarnessCapabilities(worker=True, review=False, adapter_kind="elsewhere", remote=True),
    )
    monkeypatch.setitem(
        HARNESS_REGISTRY,
        "claude-cloud",
        HarnessCapabilities(worker=True, review=False, adapter_kind="claude-cloud", remote=False),
    )
    config = _config(TASK_A)

    assert role_chain.ledger_key(RoleEntry("elsewhere", "m"), config)[1].startswith("task:")
    assert role_chain.ledger_key(CLOUD, config) == CLOUD.key


# --- one repo's cloud death ------------------------------------------------------------


def test_a_cloud_death_restricts_that_repos_cloud_entry(tmp_path: Path) -> None:
    config_a = _config(TASK_A)
    _launch_and_die(tmp_path, config_a, until=NOW + timedelta(minutes=30))

    selection = _select(config_a)

    assert selection.entry == LOCAL
    assert [item.entry for item in selection.skipped] == [CLOUD]


def test_a_cloud_death_does_not_restrict_another_repos_cloud_entry(tmp_path: Path) -> None:
    _launch_and_die(tmp_path, _config(TASK_A), until=NOW + timedelta(hours=4))

    selection = _select(_config(TASK_B))

    assert selection.entry == CLOUD
    assert selection.skipped == ()


def test_repos_that_share_a_task_share_its_restriction(tmp_path: Path) -> None:
    _launch_and_die(tmp_path, _config(TASK_A), until=NOW + timedelta(minutes=30))

    assert _select(_config(TASK_A)).entry == LOCAL


def test_the_ledger_and_the_stamp_hold_the_task_key_and_no_task_id(tmp_path: Path) -> None:
    config = _config(TASK_A)
    _launch_and_die(tmp_path, config, until=NOW + timedelta(minutes=30))

    harness, model = role_chain.ledger_key(CLOUD, config)
    assert (harness, model) in role_quota_ledger.load_restrictions()
    stamp = role_quota_ledger.role_key_for_session(tmp_path / "sessions", "claude-cloud", 7)
    assert stamp == (harness, model)
    assert TASK_A not in role_quota_ledger.ledger_path().read_text(encoding="utf-8")


def test_a_cloud_death_does_not_restrict_the_local_entry(tmp_path: Path) -> None:
    config_a = _config(TASK_A, LOCAL, CLOUD)
    _launch_and_die(tmp_path, _config(TASK_A), until=NOW + timedelta(hours=1))

    assert _select(config_a).entry == LOCAL
    assert _select(config_a).skipped == ()


def test_an_expired_cloud_restriction_restricts_nothing(tmp_path: Path) -> None:
    _launch_and_die(tmp_path, _config(TASK_A), until=NOW + timedelta(minutes=30))

    assert _select(_config(TASK_A), NOW + timedelta(minutes=31)).entry == CLOUD


# --- every lookup uses the task key ----------------------------------------------------


def test_a_tier_selection_skips_only_the_restricted_tasks_cloud_entry(tmp_path: Path) -> None:
    _launch_and_die(tmp_path, _config(TASK_A), until=NOW + timedelta(hours=1))
    config_a, config_b = _config(TASK_A), _config(TASK_B)

    tier_a, _ = model_tier.select_for_config(config_a.worker.chain, "sonnet", config_a, NOW)
    tier_b, _ = model_tier.select_for_config(config_b.worker.chain, "sonnet", config_b, NOW)

    assert tier_a is not None and tier_a.entry == LOCAL
    assert tier_b is not None and tier_b.entry == CLOUD


def test_reselecting_past_a_full_harness_honours_the_task_restriction(tmp_path: Path) -> None:
    _launch_and_die(tmp_path, _config(TASK_A), until=NOW + timedelta(hours=1))
    chain = (LOCAL, CLOUD)
    config_a, config_b = _config(TASK_A, *chain), _config(TASK_B, *chain)

    def free(harness: str) -> int | None:
        return 0 if harness == "claude-code" else 1

    from_a = role_selection.reselect_within_harness_caps(_select(config_a), free, NOW)
    from_b = role_selection.reselect_within_harness_caps(_select(config_b), free, NOW)

    assert from_a.entry is None
    assert [item.entry for item in from_a.skipped] == [CLOUD]
    assert from_b.entry == CLOUD


def test_the_own_death_window_of_the_selected_cloud_entry_is_not_covered(tmp_path: Path) -> None:
    config = _config(TASK_A)
    _launch_and_die(tmp_path, config, until=NOW + timedelta(minutes=30))
    later = NOW + timedelta(minutes=45)
    stale = role_quota_ledger.load_restrictions()
    selection = role_selection.build_selection(
        config.worker.chain, stale, later, keys=role_chain.ledger_keys(config.worker.chain, config)
    )
    harness, model = role_chain.ledger_key(CLOUD, config)

    assert selection.entry == CLOUD  # the restriction has expired
    assert not role_selection.window_covered(
        (NOW + timedelta(minutes=20)).isoformat(),
        selection,
        reason="cloud_unavailable",
        adapter_kind="claude-cloud",
        harness=harness,
        model=model,
    )


def test_a_window_stamped_by_the_restricted_cloud_entry_is_covered(tmp_path: Path) -> None:
    config = _config(TASK_A)
    _launch_and_die(tmp_path, config, until=NOW + timedelta(minutes=30))
    selection = _select(config)
    harness, model = role_chain.ledger_key(CLOUD, config)

    assert selection.entry == LOCAL
    assert role_selection.window_covered(
        (NOW + timedelta(minutes=20)).isoformat(),
        selection,
        reason="cloud_unavailable",
        adapter_kind="claude-cloud",
        harness=harness,
        model=model,
    )
