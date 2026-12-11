<!-- Held issue draft. Waits on: FRL-Q3. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# A relative config_path in fleet.json is read from repo_root by retirement but from the process cwd by the config loader

## Decision needed

What does a relative `config_path` in a `fleet.json` entry mean?

- **Option A (recommended):** relative to that entry's `repo_root`, in every reader. This is what `repo_retirement.entry_is_retired` already documents and implements ("`config_path` may be absolute ... or relative to `repo_root` ... so both shapes resolve to the same file").
- **Option B:** a relative `config_path` is a config error; the repo is skipped and reported.

Keeping today's cwd-relative loading is not a coherent option, because the cwd of the `fleet supervise` process is arbitrary. A second detail is settled here rather than left open: the anchoring goes in one helper used where registry entries are read, NOT in `global_config.config_layer_paths`. That function also receives the user's `--config` from `cli.py` (an argparse `Path`), and a relative `--config` typed from a subdirectory must keep meaning "relative to the shell cwd". The Change section implements Option A.

A registry entry can carry `config_path` as an absolute path (what `touch_repo` writes) or a relative one (older fixtures and hand-written registries). Retirement resolves a relative `config_path` against `repo_root`. Every config loader that reads the same entry passes it to `load_layered_config` unchanged, so it resolves against the process cwd; when no file is there, `load_config` silently returns dataclass defaults with no error.

Operationally, a repo whose entry has `config_path: orchestrator.config.yaml` and whose config says `fleet: {retired: true}` is reported retired by `entry_is_retired`, while the live-count walker loads defaults (`fleet.retired` false) and keeps counting its live work against fleet-wide caps. Its Lanes in the Fleet pass, its main-sync settings, the api-worker report and the runner-scaling representative all run on default config (labels, limits, Adapters) instead of the repo's own.

## Evidence

- `src/charlie_work/repo_retirement.py` `_config_path` joins a relative explicit path onto `repo_root`; `entry_is_retired` documents both shapes resolving to the same file.
- The loaders pass the raw value through: `load_layered_config(repo_root, Path(explicit_cfg) if explicit_cfg else None, ...)` in `fleet_dispatch.fleet_loop`, `fleet_dispatch.compute_api_worker_fleet_report`, the runner-scaling representative loop in `fleet_dispatch.py` (the one that checks `config.runner_scaling.enabled`), the snapshot loop in `fleet_dispatch.py` that also calls `entry_is_retired`, `fleet_lanes.py` (the out-of-band sweep loop), and `fleet_registry._iter_registered_repo_contexts` plus the second `load_layered_config` call later in `fleet_registry.py` (the local-issues check).
- `src/charlie_work/global_config.py` `config_layer_paths` returns `("repo", explicit)` unchanged; `config.find_config_path` returns it unchanged; `config.load_config` treats a nonexistent path as no config and returns defaults.
- `src/charlie_work/config_retirement_sweep.py` enumerates the same slots with `config_layer_paths(repo_root, Path(explicit) if explicit else None, ...)`, so it agrees with the loader today and must keep agreeing.
- `src/charlie_work/ci_fleet_env_strip.py` `_load_repo_config` builds `explicit = Path(entry["config_path"])` and raises `FileNotFoundError` when it does not exist relative to the cwd.
- Reproduced: with the cwd set away from `repo_root`, `entry_is_retired(entry)` is `True` while `_iter_registered_repo_contexts` yields `['owner/retired']`.

## Cause

Two modules interpret the same registry field differently. Retirement anchors a relative path at `repo_root`; the loaders never anchor it, and the loader treats a missing file as "no config" rather than an error, so the mismatch is silent.

## Change

- Add to `src/charlie_work/repo_retirement.py`:
  ```python
  def entry_config_path(repo_root: Path, entry: Mapping[str, Any]) -> Path | None:
      """Return a registry entry's explicit config path, anchored at repo_root.

      ``config_path`` may be absolute (what ``touch_repo`` writes) or relative
      to ``repo_root``. Returns None when the entry records no config_path.
      """
      raw = entry.get("config_path")
      if not raw:
          return None
      path = Path(str(raw))
      return path if path.is_absolute() else repo_root / path
  ```
  and make `entry_is_retired` and `touched_retired_flag` use it so there is one rule.
- Replace every `Path(explicit_cfg) if explicit_cfg else None` (and the matching `entry.get("config_path")` read) that feeds `load_layered_config` from a registry entry with `entry_config_path(repo_root, entry)`: the six call sites in `fleet_dispatch.py` and `fleet_lanes.py` and the two in `fleet_registry.py` listed under Evidence. `fleet_registry.py` already imports `repo_retirement` as `_retirement`; `fleet_dispatch.py` and `fleet_lanes.py` already import from `repo_retirement`.
- In `src/charlie_work/config_retirement_sweep.py`, pass `entry_config_path(repo_root, entry)` to `config_layer_paths` so the sweep enumerates the same slot the loader reads.
- In `src/charlie_work/ci_fleet_env_strip.py` `_load_repo_config`, use `entry_config_path(root, entry)` for `explicit`.
- Do NOT change `global_config.config_layer_paths`, `load_layered_config`, `find_config_path` or `load_config`. `cli.py` passes the user's `--config` into `load_layered_config`, and that must keep resolving relative to the shell cwd.
- Read path only. Do not rewrite `config_path` in `fleet.json`, and do not change what `touch_repo` writes.

## Tests

Add `tests/test_fleet_registry_relative_config_path.py`. Both tests fail today (the walker yields the retired repo; `entry_config_path` does not exist) and must pass after the fix.

```python
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from charlie_work.fleet_registry import _iter_registered_repo_contexts
from charlie_work.repo_retirement import entry_is_retired


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _write_fleet(fleet_dir: Path, repos: object) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


def test_live_count_walker_and_entry_is_retired_agree_on_relative_config_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "orchestrator.config.yaml").write_text(
        "fleet:\n  retired: true\n", encoding="utf-8"
    )
    state = repo / ".var" / "charlie-work"
    state.mkdir(parents=True)
    entry = {
        "repo_root": str(repo),
        "config_path": "orchestrator.config.yaml",
        "state_dir": str(state),
        "last_seen": _now(),
    }
    fleet_dir = tmp_path / "fleet"
    _write_fleet(fleet_dir, {"owner/retired": entry})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    assert entry_is_retired(entry) is True
    yielded = list(_iter_registered_repo_contexts(str(fleet_dir), []))
    assert [key for key, *_ in yielded] == []


def test_entry_config_path_anchors_relative_path_at_repo_root(tmp_path: Path) -> None:
    from charlie_work.repo_retirement import entry_config_path

    repo = tmp_path / "repo"
    absolute = tmp_path / "elsewhere" / "custom.yaml"

    assert entry_config_path(repo, {"config_path": "orchestrator.config.yaml"}) == (
        repo / "orchestrator.config.yaml"
    )
    assert entry_config_path(repo, {"config_path": str(absolute)}) == absolute
    assert entry_config_path(repo, {"config_path": None}) is None
    assert entry_config_path(repo, {"config_path": ""}) is None
    assert entry_config_path(repo, {}) is None
```

Existing tests: many fleet fixtures use `config_path: "orchestrator.config.yaml"` (for example `tests/test_fleet_dispatch_loop.py`, `tests/test_fleet_dispatch_loop_pass.py`, `tests/test_fleet_dispatch_loop_errors.py`, `tests/test_fleet_lane_deadline*.py`, `tests/test_fleet_stop.py`, `tests/test_fleet_pause_launch_override.py`, `tests/test_github_budget_fleet_wiring.py`). With the change applied at the sites above, these suites, `tests/test_fleet_registry.py`, `tests/test_fleet_repo_retirement*.py`, `tests/test_ci_fleet_env_strip.py` and `tests/test_main_sync*.py` were run and stayed green. If one turns red in your branch because a fixture now loads a repo-local config it used to ignore, fix the fixture so it states the config it means; never delete or skip it.

## Out of scope

- Changing how `--config` on the command line is resolved.
- Rejecting relative paths (Option B) or rewriting stored paths to absolute.
- Blank `state_dir` and rootless entries; they have their own issues.
- Any shared registry-entry type or larger refactor of registry reading.

Background: docs/design/2026-12-11-deepening-fleet-registry-lane.md (proposed design, not yet merged).
