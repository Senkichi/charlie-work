"""The merge preflight hook denies when fleet.json is present but malformed.

``_load_fleet_roots`` returned ``None`` (deny every merge-shaped call) only
for an unreadable file or a non-object top level. A ``repos`` value that is
not an object, an entry that is not an object, or an entry whose
``repo_root`` is not a non-empty string were dropped silently, so a damaged
registry read as a smaller fleet and merges into the dropped repos passed as
out of scope. These pins hold the fail-closed reading for each shape, and the
unchanged ``{}`` reading for a registry that simply lists no repos.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from charlie_work import merge_preflight_hook as hook

_GOOD = {"repo_root": "C:/x/good"}


@pytest.fixture(autouse=True)
def _fresh_fleet_route_cache() -> Iterator[None]:
    from charlie_work import fleet_paths

    fleet_paths._FLEET_PROBE_CACHE.clear()
    fleet_paths._ADMIN_SHARE_WARNED.clear()
    yield
    fleet_paths._FLEET_PROBE_CACHE.clear()
    fleet_paths._ADMIN_SHARE_WARNED.clear()


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from charlie_work import layout

    path = tmp_path / "fleet.json"
    monkeypatch.setattr(layout, "fleet_registry_path", lambda override=None: path)
    return path


def _write(path: Path, document: dict[str, Any]) -> None:
    path.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize(
    "repos",
    [[], ["Owner/Good"], "x", 7, None],
    ids=["empty-list", "list", "str", "int", "null"],
)
def test_non_object_repos_denies(registry: Path, repos: object) -> None:
    _write(registry, {"version": 1, "repos": repos})

    assert hook._load_fleet_roots() is None


@pytest.mark.parametrize("entry", ["x", [], 7, None], ids=["str", "list", "int", "null"])
def test_non_object_entry_denies(registry: Path, entry: object) -> None:
    _write(registry, {"version": 1, "repos": {"Owner/Good": _GOOD, "Owner/Bad": entry}})

    assert hook._load_fleet_roots() is None


@pytest.mark.parametrize(
    "root",
    ["__absent__", None, "", 7, ["C:/x"]],
    ids=["absent", "null", "blank", "int", "list"],
)
def test_entry_without_a_string_repo_root_denies(registry: Path, root: object) -> None:
    bad: dict[str, Any] = {"name_with_owner": "Owner/Bad"}
    if root != "__absent__":
        bad["repo_root"] = root
    _write(registry, {"version": 1, "repos": {"Owner/Good": _GOOD, "Owner/Bad": bad}})

    assert hook._load_fleet_roots() is None


@pytest.mark.parametrize(
    "document",
    [{"version": 1}, {"version": 1, "repos": {}}],
    ids=["repos-absent", "repos-empty"],
)
def test_registry_listing_no_repos_is_still_an_empty_fleet(
    registry: Path, document: dict[str, Any]
) -> None:
    _write(registry, document)

    assert hook._load_fleet_roots() == {}


def test_well_formed_registry_still_maps_roots(registry: Path) -> None:
    _write(registry, {"version": 1, "repos": {"Owner/Good": _GOOD}})

    assert hook._load_fleet_roots() == {"owner/good": Path("C:/x/good")}


def test_decide_denies_a_bash_merge_under_a_list_valued_repos(
    registry: Path, tmp_path: Path
) -> None:
    _write(registry, {"version": 1, "repos": []})

    reason = hook._decide("Bash", {"command": "gh pr merge 1 --squash"}, tmp_path)

    assert reason is not None
    assert "registry" in reason.lower()
