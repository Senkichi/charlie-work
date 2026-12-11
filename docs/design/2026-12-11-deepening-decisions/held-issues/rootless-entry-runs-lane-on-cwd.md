<!-- Held issue draft. Waits on: FRL-Q1. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# The Fleet pass runs a Lane on the process cwd for a registry entry with no repo_root instead of skipping it as stale

## Decision needed

Should a `fleet.json` entry with no usable `repo_root` (`null`, `""` or absent) stop meaning "the process cwd" everywhere and be treated as a stale entry?

- **Option A (recommended):** yes. In the Fleet pass it takes the existing issue 1372 stale branch: an ok result with `stale` and `pass_skipped`, one `fleet_registry_stale_entry` event in the Fleet's own events.db, no Lane, and the key goes into the stale list that prune-after-grace uses. `fleet status` lists it under `stale`. Every other Fleet reader skips it. Note that prune-after-grace deletes a stale entry from `fleet.json` only when its `last_seen` is older than the grace window; an entry with no parseable `last_seen` is never pruned.
- **Option B:** same skip-and-report everywhere, but keep rootless entries out of the stale list so prune-after-grace never deletes them.

The cwd is never a registered repo, so keeping today's behaviour is not recommended. The Change section implements Option A.

When a registry entry has `repo_root` set to `null`, `""`, or no `repo_root` key, `fleet_dispatch.fleet_loop` computes `repo_root = Path(".")`, which passes the `is_dir()` stale check, and builds a full Lane against the process working directory: it loads that directory's config, takes its state lock, builds its GitHub client and `OrchestratorApp`, and submits the Lane under the damaged entry's key. The `fleet supervise` process usually runs from the orchestrator's own checkout, so a damaged entry can make the Fleet pass dispatch, merge and reap against the wrong repo.

`charlie fleet status` has the same shape: the rootless entry is reported as a live repo with the cwd's status instead of a stale row. `touch_repo` always writes `repo_root`, so this needs a damaged or hand-edited registry; the consequence when it happens is high.

## Evidence

- `src/charlie_work/fleet_dispatch.py` `fleet_loop`: the comment above `repo_root = Path(entry.get("repo_root") or "")` says the default exists because "the is_dir() check below already has the right answer for a bad path". `Path("")` is `Path(".")` and `is_dir()` is `True`, so the issue 1372 stale branch is skipped, the key is appended to `touched_repo_keys`, and `load_layered_config`, `runtime_paths`, `GitHub` and `OrchestratorApp` are built for the cwd. Reproduced: `OrchestratorApp.call_count == 1` for `null`, `""` and an absent key.
- `src/charlie_work/fleet_status.py`: `repo_root = Path(entry.get("repo_root") or "")` then `if not repo_root.exists(): stale.append(...)`. Reproduced: the rootless key appears in `data["repos"]` and `data["stale"]` is empty.
- The same idiom, read and not run: `fleet_lanes.py` (out-of-band sweep loop, skips on `not repo_root.is_dir()`), and in `fleet_dispatch.py` `compute_api_worker_fleet_report` (first loop over `repos.items()`), the host-wide anchor loop that sets `anchor_root`, the runner-scaling representative loop, and the snapshot loop that also calls `entry_is_retired`.
- The issue 1372 contract lives in `tests/test_issue_1372_fleet_registry_stale.py::test_fleet_loop_stale_entry_skipped_and_warned_to_daemon` (ok result, `stale` true, key in `data["stale"]`, one warning-level `fleet_registry_stale_entry` event in `<fleet_dir>/events.db`).

## Cause

`entry.get("repo_root") or ""` was introduced to stop `Path(None)` raising, on the assumption that an empty path fails the following existence check. The empty path is the cwd, which always exists, so a missing root is treated as a valid repo.

## Change

- In `src/charlie_work/fleet_dispatch.py` `fleet_loop`, replace the `repo_root` line and the stale condition with:
  ```python
  repo_root_str = entry.get("repo_root")
  repo_root = Path(repo_root_str or "")
  if not repo_root_str or not repo_root.is_dir():
  ```
  Inside the existing stale branch, keep the event kind `fleet_registry_stale_entry`, the `log_event(fleet_state_path, ...)` call, the `CommandResult(True, ..., {"stale": True, "pass_skipped": True})` and `stale_keys.append(repo_key)`. For the rootless case only, set the payload `"repo_root"` to `""` (not `"."`) and `"reason"` to `"repo_root_unrecorded"`, and use the message `f"repo_root not recorded, stale entry skipped: {repo_key}"`. The existing case keeps `"reason": "repo_root_missing"` and its current message. Rewrite the comment above so it no longer claims `is_dir()` handles a missing value.
- In `src/charlie_work/fleet_status.py`, read `repo_root_str = entry.get("repo_root") or ""` and report the entry under `stale` when `not repo_root_str or not repo_root.exists()`, with `"repo_root": repo_root_str` in the row. The retired branch stays first and unchanged.
- In `src/charlie_work/fleet_lanes.py` and in `fleet_dispatch.py` `compute_api_worker_fleet_report`, the `anchor_root` loop, the runner-scaling representative loop and the snapshot loop: treat a falsy `entry.get("repo_root")` exactly like a root that is not a directory at that site (skip the entry, or leave `config` as `None` in the snapshot loop). The `repo_root=Path(entry.get("repo_root") or "")` argument inside the api-worker live count is only reached for keys already in `repo_configs`, so it needs no change.
- Do not change the event kind, the `stale` and `pass_skipped` keys, `_prune_stale_registry_entries`, or any label string. Events keep going through `log_event` on the Fleet's `fleet_state_path` as today (CLAUDE.md instrumentation invariant). Do not write to `fleet.json` outside the existing prune path.

## Tests

Add `tests/test_fleet_rootless_entry_stale.py`. Both tests fail today (a Lane is built for the cwd; `fleet status` aggregates the cwd) and must pass after the fix.

```python
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
)
from test_fleet_dir_flag_registry import _run
from charlie_work.config import OrchestratorConfig
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.instrumentation import query_events


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _write_fleet(fleet_dir: Path, repos: object) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


def _rootless_entry(root_value: object) -> dict[str, object]:
    entry: dict[str, object] = {"name_with_owner": "owner/rootless"}
    if root_value != "__absent__":
        entry["repo_root"] = root_value
    return entry


@pytest.mark.parametrize("root_value", [None, "", "__absent__"])
def test_fleet_loop_treats_rootless_entry_as_stale_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    cwd_repo = tmp_path / "supervisor-cwd"
    (cwd_repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(cwd_repo)
    _write_fleet(fleet_dir, {"owner/rootless": _rootless_entry(root_value)})

    with (
        patch("charlie_work.fleet_dispatch.load_layered_config") as mock_cfg,
        patch("charlie_work.fleet_dispatch.runtime_paths") as mock_paths,
        patch("charlie_work.fleet_dispatch.GitHub") as mock_gh,
        patch("charlie_work.fleet_dispatch.OrchestratorApp") as mock_app,
    ):
        mock_cfg.return_value = OrchestratorConfig()
        mock_p = MagicMock()
        mock_p.root = cwd_repo / ".var" / "charlie-work"
        mock_paths.return_value = mock_p
        mock_gh.return_value = MagicMock()
        mock_a = MagicMock()
        mock_a.loop.return_value = MagicMock(ok=True, message="ok", data={})
        mock_app.return_value = mock_a

        result = fleet_loop(
            fleet_dir_override=str(fleet_dir), global_config=None, work_only=False
        )

    assert mock_app.call_count == 0
    assert result.data["repos"]["owner/rootless"].get("stale") is True
    assert "owner/rootless" in result.data.get("stale", [])
    stale_events = [
        e
        for e in query_events(fleet_dir / "state.json", kind="fleet_registry_stale_entry")
        if e["payload"]["repo_key"] == "owner/rootless"
    ]
    assert [e["payload"]["reason"] for e in stale_events] == ["repo_root_unrecorded"]


@pytest.mark.parametrize("root_value", [None, "", "__absent__"])
def test_fleet_status_reports_rootless_entry_as_stale_not_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_value: object
) -> None:
    fleet_dir = tmp_path / "override-fleet"
    cwd_repo = tmp_path / "supervisor-cwd"
    (cwd_repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(cwd_repo)
    entry = _rootless_entry(root_value)
    entry["last_seen"] = _now()
    _write_fleet(fleet_dir, {"owner/rootless": entry})

    result = _run("status", str(fleet_dir))

    assert "owner/rootless" not in result.data["repos"]
    assert [s["repo_key"] for s in result.data["stale"]] == ["owner/rootless"]
```

Existing tests:

- `tests/test_fleet_dispatch_api_worker.py::test_compute_api_worker_fleet_report_skips_repo_with_null_repo_root`: its assertion (`report is None or isinstance(report, ApiWorkerFleetReport)`) still passes, but its docstring says a null root falls back to the cwd "matching the pre-existing behavior". Reword the docstring to say a null root is skipped. Keep the test.
- `tests/test_issue_1372_fleet_registry_stale.py`, `tests/test_charlie_work_fleet_status.py`, `tests/test_issue_1941_fleet_status_fanout.py` and the `tests/test_fleet_dispatch_loop*.py` files must stay green unchanged.

## Out of scope

- `charlie fleet review-queue` and `charlie fleet operator-queue`, which crash on the same entry. Separate issue.
- Blank `state_dir` in the live-count walker. Separate issue.
- Changing prune-after-grace or the grace window.
- Any shared registry-entry type or larger refactor of registry reading.

Background: docs/design/2026-12-11-deepening-fleet-registry-lane.md (proposed design, not yet merged).
