<!-- Held issue draft. Waits on: FRL-Q5. Not filed. File with labels bug and automated-ready once decided, then delete this file. -->

# A fleet.json whose repos field is not a mapping crashes every Fleet pass and every fleet command with AttributeError

## Decision needed

What should writers do with a `fleet.json` whose `repos` is valid JSON but not an object (`[]`, `null`, a string, a number)?

- **Option A (recommended):** treat it exactly like corrupt JSON today. `_load_registry` returns the empty registry, readers see zero repos, and the next `touch_repo` overwrites the file with a fresh registry. This matches the existing "Corrupt registry, start fresh" contract for a non-object top level and unblocks writers, which crash today too. The cost is that the damaged bytes are overwritten on the next registration, so the change logs a warning naming the file when it happens.
- **Option B:** readers see zero repos, but writers refuse to overwrite the file and log loudly until an operator fixes it by hand. This preserves the damaged content but leaves every command that registers its repo broken until then.

The Change section below implements Option A.

When `fleet.json` is valid JSON whose top level is an object but whose `repos` value is not an object, every reader of the registry raises `AttributeError`. That covers the Fleet pass (`fleet_loop`), `charlie fleet status`, `charlie fleet review-queue` and `charlie fleet operator-queue`. Writers fail too: `touch_repo` raises `AttributeError: 'list' object has no attribute 'get'`, and `touch_repo` is called from `cli.build_app`, so per-repo commands that register their repo also fail outside dry-run.

The Fleet pass call sits outside the per-Lane containment, so the exception reaches the outer `except Exception` in `run_fleet_supervise` and the `fleet supervise` process exits with code 1 (read trace, not run end to end). One malformed field therefore stops the whole Fleet instead of degrading to an empty Fleet, which is what a missing file, corrupt JSON, or a non-object top level already do.

## Evidence

- `src/charlie_work/fleet_registry.py` `_load_registry` returns `_empty_registry()` for a missing file, for `json.JSONDecodeError`/`OSError`, and when the top level is not a `dict`. For a `dict` it only runs `data.setdefault("repos", {})`, so a present non-mapping `repos` is returned unchanged.
- `fleet_registry._select_repos` then runs `repos_map.items()` and raises `AttributeError: 'list' object has no attribute 'items'` (or `'NoneType'`, `'str'`). Reproduced for `status`, `review-queue`, `operator-queue` and `fleet_dispatch.fleet_loop`.
- `fleet_registry.touch_repo` runs `repos = data.setdefault("repos", {})` then `repos.get(name_with_owner, {})`. Reproduced with `repos: []`: `AttributeError: 'list' object has no attribute 'get'`.
- `fleet_dispatch.run_fleet_supervise` calls `fleet_loop(...)` with no local containment; the next handler is the outer `except Exception` that sets exit code 1.
- Other code already treats a non-dict `repos` as empty: `capacity_starvation_escalation.py` and the baseline reconciliation in `fleet_loop` (`registry_repos = registry.get("repos")` with an `isinstance(registry_repos, dict)` check).

## Cause

`_load_registry` validates the shape of the top level but not the shape of `repos`, so a structurally corrupt registry escapes the "start fresh" path and fails later in every caller.

## Change

- In `src/charlie_work/fleet_registry.py` `_load_registry`, after the `isinstance(data, dict)` check and before the `setdefault` calls, add:
  ```python
  if not isinstance(data.get("repos", {}), dict):
      logger.warning(
          "fleet registry %s has a non-mapping 'repos' (%s); treating it as empty",
          fleet_json_path,
          type(data.get("repos")).__name__,
      )
      return _empty_registry()
  ```
- That is the whole fix. Every reader and writer goes through `_load_registry`, so `_select_repos`, `touch_repo`, `_touch_registry_last_seen` and `_prune_stale_registry_entries` all see `{"repos": {}}`. The next `touch_repo` rewrites the file through the existing `save_state` path, which already uses the atomic JSON write helpers (CLAUDE.md: all JSON state writes are atomic). Do not add a new write path.
- Do not change `_empty_registry()`, `FLEET_REGISTRY_VERSION`, or any on-disk field name in `fleet.json`.
- Do not change the baseline reconciliation in `fleet_loop`. It already passes `live_repo_keys or None` to `_build_fleet_attention_digest`, so an empty registry disables membership GC instead of deleting baseline keys. Leave that as it is.
- Do not add `isinstance` checks at each caller; the loader is the single place.

## Tests

Add `tests/test_fleet_registry_non_mapping_repos.py`. Every test in it fails today (`AttributeError`, or the raw value returned from `_load_registry`) and must pass after the fix.

```python
from __future__ import annotations

import json
from pathlib import Path

import pytest

from _fleet_dispatch_fixtures import (  # noqa: F401  (autouse hermeticity)
    _patch_ci_fleet_dirty_for_hermetic_tests,
    _patch_self_deploy_for_fleet_tests,
)
from test_fleet_dir_flag_registry import _run
from charlie_work import fleet_registry
from charlie_work.fleet_dispatch import fleet_loop
from charlie_work.fleet_registry import _load_registry, touch_repo
from charlie_work.github import GitHub
from charlie_work.paths import runtime_paths


def _write_fleet(fleet_dir: Path, repos: object) -> None:
    fleet_dir.mkdir(parents=True, exist_ok=True)
    (fleet_dir / "fleet.json").write_text(
        json.dumps({"version": 1, "repos": repos}), encoding="utf-8"
    )


@pytest.mark.parametrize("repos_value", [[], None, "x", 7])
def test_load_registry_treats_non_mapping_repos_as_empty(
    tmp_path: Path, repos_value: object
) -> None:
    _write_fleet(tmp_path, repos_value)

    registry = _load_registry(tmp_path / "fleet.json")

    assert registry["repos"] == {}


@pytest.mark.parametrize("fleet_command", ["status", "review-queue", "operator-queue"])
@pytest.mark.parametrize("repos_value", [[], None, "x"])
def test_read_only_command_survives_non_mapping_repos(
    tmp_path: Path, fleet_command: str, repos_value: object
) -> None:
    fleet_dir = tmp_path / "override-fleet"
    _write_fleet(fleet_dir, repos_value)

    result = _run(fleet_command, str(fleet_dir))

    assert result.data["repos"] == {}


def test_fleet_loop_survives_non_mapping_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fleet_dir = tmp_path / "fleet"
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(fleet_dir))
    _write_fleet(fleet_dir, [])

    result = fleet_loop(fleet_dir_override=str(fleet_dir), global_config=None, work_only=False)

    assert result.data["repos"] == {}


def test_touch_repo_rewrites_non_mapping_repos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # touch_repo refuses repo roots under the system temp dir (issue 1372);
    # point that guard somewhere else so the tmp_path repo can register.
    monkeypatch.setattr(fleet_registry, "_get_temp_dir", lambda: str(tmp_path / "not-temp"))
    fleet_dir = tmp_path / "fleet"
    _write_fleet(fleet_dir, [])
    repo_root = tmp_path / "repo"
    repo_root.mkdir()

    class FakeGitHub(GitHub):
        def name_with_owner(self) -> str:
            return "owner/repo"

    paths = runtime_paths(repo_root, ".var/charlie-work")
    touch_repo(str(fleet_dir), repo_root, paths, FakeGitHub(repo_root=repo_root))

    data = json.loads((fleet_dir / "fleet.json").read_text(encoding="utf-8"))
    assert list(data["repos"]) == ["owner/repo"]
```

No existing test pins the crash. `tests/test_fleet_registry.py`, `tests/test_fleet_dir_flag_registry.py` and `tests/test_issue_1372_fleet_registry_stale.py` must stay green.

## Out of scope

- Validating the shape of individual entries inside `repos` (an entry that is not an object, or a field of the wrong type). Leave per-entry handling as it is.
- Quarantining or backing up the damaged file. A warning is enough for this change.
- Rootless entries and blank `state_dir` entries; they have their own issues.
- Any shared registry-entry type or larger refactor of registry reading.

Background: docs/design/2026-12-11-deepening-fleet-registry-lane.md (proposed design, not yet merged).
