from __future__ import annotations

import pytest

import charlie_work.pending_sync as pending_sync
import charlie_work.supervise as supervise

_REEXPORTED_CALLABLES = [
    "_pending_sync_marker_path",
    "_write_marker",
    "_read_marker",
    "_parse_marker_timestamp",
    "_pending_sync_age_seconds",
    "_clear_marker",
    "record_sync_deferral",
]


@pytest.mark.parametrize("name", _REEXPORTED_CALLABLES)
def test_supervise_reexports_pending_sync_callables(name: str) -> None:
    assert getattr(supervise, name) is getattr(pending_sync, name)


def test_supervise_reexports_the_result_type() -> None:
    assert supervise.SyncDeferral is pending_sync.SyncDeferral


def test_supervise_reexports_the_default_bound() -> None:
    assert supervise.DEFAULT_SYNC_STARVATION_SECONDS == 14400
    assert (
        supervise.DEFAULT_SYNC_STARVATION_SECONDS is pending_sync.DEFAULT_SYNC_STARVATION_SECONDS
    )


def test_doctor_reads_the_emitted_kind() -> None:
    import inspect

    import charlie_work.doctor_sync_starvation as doctor_mod

    assert pending_sync.SELF_DEPLOY_SYNC_STARVED_KIND == "self_deploy_sync_starved"
    source = inspect.getsource(doctor_mod)
    assert "SELF_DEPLOY_SYNC_STARVED_KIND" in source
    assert 'kind="self_deploy_sync_starved"' not in source
