<!-- Held issue draft. Waits on: FRL-Q2. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# The fleet live-count walker treats a blank or null state_dir as the process cwd instead of skipping and reporting the repo

`fleet_registry._iter_registered_repo_contexts`, the walker behind the fleet-wide Worker and Reviewer cap census and the main-sync pass, turns a registry entry whose `state_dir` is `null`, `""` or absent into `state_dir = Path(".")`, the process working directory. The comment directly above the line says such an entry should be skipped and reported, and `count_fleet_live_sessions` documents "state_dir missing" as a reason a repo lands in `skipped_repos`. Neither happens: the repo is yielded with a cwd-relative state dir.

Most of the time the census still skips the repo later, because `<cwd>/dispatches/sessions` usually does not exist, so the count is right for the wrong reason. It goes wrong when `devin.sessions_dir` or `review_dispatch.reviews_dir` is configured (the dir then resolves against `repo_root`, while the lock-free census read uses `./state.json`), or when the cwd happens to contain a `dispatches/sessions` directory. `main_sync._run_pass` consumes the same walker and builds its write gate on `./state.json` for that repo (read trace). `touch_repo` always records `state_dir`, so this needs a damaged entry.

## Evidence

- `src/charlie_work/fleet_registry.py` `_iter_registered_repo_contexts` runs `state_dir = Path(entry.get("state_dir") or "")` and then `if not state_dir.exists(): ... skipped_repos.append(...); continue`.
- The comment above that line says a null value behaves like a missing key and "then the state_dir.exists() check skips + reports the repo". `Path("")` is `Path(".")`, whose `exists()` is `True`, so the check never fires.
- Reproduced: with the cwd set to an unrelated existing directory, the walker yields `('owner/blank', <repo>, PosixPath('.'), OrchestratorConfig(...))` and `skipped_repos` is `[]`, for `""`, `None` and an absent key.
- `src/charlie_work/fleet_live_counts.py` `count_fleet_live_sessions_with_adapter_kinds` derives the sessions dir from `state_dir` (unless `devin.sessions_dir` is set) and reads `state_dir / "state.json"` lock-free for ghost corroboration.
- `src/charlie_work/main_sync.py` `_run_pass` iterates the same walker.

## Cause

The `or ""` idiom was added to avoid `Path(None)` raising, on the assumption that an empty path fails `exists()`. It does not: the empty path is the cwd, which always exists.

## Change

- In `src/charlie_work/fleet_registry.py` `_iter_registered_repo_contexts`, replace `state_dir = Path(entry.get("state_dir") or "")` with:
  ```python
  state_dir_str = entry.get("state_dir")
  if not state_dir_str:
      logger.warning(
          f"Skipping fleet live-count for {name_with_owner}: state_dir not recorded"
      )
      skipped_repos.append(name_with_owner)
      continue
  state_dir = Path(state_dir_str)
  ```
  and keep the existing `if not state_dir.exists():` branch after it unchanged.
- Rewrite the comment above it so it describes the new behaviour (a falsy `state_dir` is skipped and reported, never the cwd). Do not reintroduce `or ""`.
- Do not change the walker's yield tuple, its signature, or the `skipped_repos` list contract; `count_fleet_live_sessions`, `count_fleet_live_reviews`, `count_fleet_live_sessions_with_adapter_kinds` and `main_sync._run_pass` call it.
- Observable change: `main_sync._run_pass` now lists such a repo as unresolved instead of main-syncing it with a cwd-relative state path. That is intended.

## Tests

Add `tests/test_fleet_live_count_blank_state_dir.py`. It fails today (the walker yields the repo with `PosixPath('.')`) and must pass after the fix.

```python
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from charlie_work.fleet_registry import _iter_registered_repo_contexts


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _write_fleet(fleet_dir: Path, repos: object) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


@pytest.mark.parametrize("state_value", ["", None, "__absent__"])
def test_live_count_walker_skips_and_reports_blank_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_value: object
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    entry: dict[str, object] = {
        "repo_root": str(repo),
        "config_path": str(repo / "orchestrator.config.yaml"),
        "last_seen": _now(),
    }
    if state_value != "__absent__":
        entry["state_dir"] = state_value
    fleet_dir = tmp_path / "fleet"
    _write_fleet(fleet_dir, {"owner/blank": entry})
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    skipped: list[str] = []
    yielded = list(_iter_registered_repo_contexts(str(fleet_dir), skipped))

    assert yielded == []
    assert skipped == ["owner/blank"]
```

Existing tests:

- `tests/test_fleet_registry.py::test_count_fleet_live_sessions_skips_repo_with_null_state_dir`: its assertion (the repo is in `skipped_repos`) stays green, but its docstring describes the cwd fallback ("fall back to cwd ... because the resolved sessions_dir under cwd does not exist"). Update the docstring to say a null `state_dir` is skipped and reported directly. Keep the test.
- `tests/test_issue_3141_fleet_census_lock_free.py`, `tests/test_fleet_registry_ghost_corroboration.py` and the `tests/test_main_sync*.py` files must stay green.

## Out of scope

- The same `or ""` idiom applied to `repo_root` in `fleet_dispatch.py`, `fleet_lanes.py` and `fleet_status.py`. Separate issue.
- How a relative `config_path` is resolved by this walker. Separate issue.
- Any shared registry-entry type or redesign of the walker.

Background: docs/design/2026-12-11-deepening-fleet-registry-lane.md (proposed design, not yet merged).
