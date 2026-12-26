from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from . import layout
from .config import DEFAULT_CONFIG_FILENAME
from .file_lock import ByteRangeFileLock, try_acquire_byte_range_lock
from .fleet_paths import warn_fleet_dir_virtualization_on_write

from .fleet_live_counts import count_fleet_live_sessions_with_adapter_kinds

from .registered_repos import (  # noqa: F401
    FleetRegistry,
    RegisteredRepo,
    RegistryLoad,
    Unresolved,
    UnresolvedReason,
    parse_registry,
    read_fleet_registry,
)
from .github import GitHub, GitHubError, GitHubLike
from .paths import RepoNotFoundError, RuntimePaths, find_repo_root, runtime_paths
from . import repo_retirement as _retirement
from .safe_path import contains
from .state import save_state, state_lock

if TYPE_CHECKING:
    from .config import OrchestratorConfig, RuntimeConfig

logger = logging.getLogger(__name__)


def _get_temp_dir() -> str:
    return tempfile.gettempdir()


_FLEET_THREAD_LOCKS: dict[str, threading.Lock] = {}
_FLEET_THREAD_LOCKS_GUARD = threading.Lock()


def _fleet_thread_lock_for(path: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path))
    with _FLEET_THREAD_LOCKS_GUARD:
        lock = _FLEET_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FLEET_THREAD_LOCKS[key] = lock
        return lock


FLEET_REGISTRY_VERSION = 1


def _empty_registry() -> dict[str, Any]:
    return {"version": FLEET_REGISTRY_VERSION, "repos": {}}


def _load_registry(fleet_json_path: Path) -> dict[str, Any]:
    if not fleet_json_path.exists():
        return _empty_registry()
    try:
        with fleet_json_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return _empty_registry()
    if not isinstance(data, dict):
        return _empty_registry()
    if not isinstance(data.get("repos", {}), dict):
        logger.warning(
            "fleet registry %s has a non-mapping 'repos' (%s); treating it as empty",
            fleet_json_path,
            type(data.get("repos")).__name__,
        )
        return _empty_registry()
    data.setdefault("version", FLEET_REGISTRY_VERSION)
    data.setdefault("repos", {})
    return data


def _resolved_canonical_root(path: Path) -> Path | None:
    try:
        return find_repo_root(path, explicit=True)
    except RepoNotFoundError:
        return None


def touch_repo(
    fleet_dir_override: str | None,
    repo_root: Path,
    paths: RuntimePaths,
    gh: GitHubLike,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    try:
        name_with_owner = gh.name_with_owner()
    except GitHubError as exc:
        logger.debug(f"Skipping fleet registration: gh repo view failed: {exc}")
        fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)
        return _load_registry(fleet_json_path)

    fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)

    if dry_run:
        return _load_registry(fleet_json_path)

    temp_root = Path(_get_temp_dir())
    if contains(temp_root, repo_root):
        logger.warning(
            "Skipping fleet registration: repo_root %s resolves under the "
            "system temp directory %s — a repo under the temp dir is not a "
            "fleet lane (issue #1372).",
            repo_root,
            temp_root,
        )
        return _load_registry(fleet_json_path)

    warn_fleet_dir_virtualization_on_write(fleet_json_path.parent, context="writing fleet.json")

    fleet_json_path.parent.mkdir(parents=True, exist_ok=True)

    with state_lock(fleet_json_path):
        data = _load_registry(fleet_json_path)
        repos = data.setdefault("repos", {})

        entry = repos.get(name_with_owner, {})

        now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        updated_entry = {
            "repo_root": str(repo_root),
            "name_with_owner": name_with_owner,
            "config_path": str(repo_root / DEFAULT_CONFIG_FILENAME),
            "state_dir": str(paths.root),
            "first_seen": entry.get("first_seen", now) if entry else now,
            "last_seen": now,
        }

        existing_root_str = entry.get("repo_root") if entry else None
        if existing_root_str and existing_root_str != str(repo_root):
            normalized_existing = _resolved_canonical_root(Path(existing_root_str))
            if normalized_existing is not None and normalized_existing != repo_root:
                logger.warning(
                    "touch_repo: refusing to repoint %s registry entry from "
                    "%s to %s -- the existing root is still a live git repo, "
                    "so this looks like a sibling clone, not a move "
                    "(issue #1376). Keeping the canonical root; only bumping "
                    "last_seen.",
                    name_with_owner,
                    existing_root_str,
                    repo_root,
                )
                updated_entry = {
                    "repo_root": existing_root_str,
                    "name_with_owner": name_with_owner,
                    "config_path": entry.get("config_path")
                    or str(Path(existing_root_str) / DEFAULT_CONFIG_FILENAME),
                    "state_dir": entry.get("state_dir") or str(paths.root),
                    "first_seen": entry.get("first_seen", now),
                    "last_seen": now,
                }

        updated_entry[_retirement.RETIRED_FIELD] = _retirement.touched_retired_flag(updated_entry)
        repos[name_with_owner] = updated_entry
        data["repos"] = repos

        return save_state(fleet_json_path, data)


def _iter_registered_repo_contexts(
    fleet_dir_override: str | None,
    skipped_repos: list[str],
) -> Iterator[tuple[str, Path, Path, OrchestratorConfig]]:
    for repo in read_fleet_registry(fleet_dir_override).repos:
        name_with_owner = repo.key
        if repo.repo_root is None:
            continue

        repo_root = repo.repo_root

        if not repo_root.exists():
            logger.warning(
                f"Skipping fleet live-count for {name_with_owner}: repo_root {repo_root} does not exist"
            )
            skipped_repos.append(name_with_owner)
            continue

        if not (repo_root / ".git").exists():
            logger.warning(
                f"Skipping fleet live-count for {name_with_owner}: repo_root {repo_root} is not a git worktree"
            )
            skipped_repos.append(name_with_owner)
            continue

        state_dir = repo.state_dir
        if state_dir is not None and not state_dir.exists():
            logger.warning(
                f"Skipping fleet live-count for {name_with_owner}: state_dir {state_dir} does not exist"
            )
            skipped_repos.append(name_with_owner)
            continue

        config = repo.load_config()
        if isinstance(config, Unresolved):
            exc = config.error if config.error is not None else config.detail
            logger.warning(
                f"Skipping fleet live-count for {name_with_owner}: "
                f"failed to load repo config for {repo_root}: {exc}"
            )
            skipped_repos.append(name_with_owner)
            continue
        repo_config = config

        if state_dir is None:
            state_dir = runtime_paths(repo_root, repo_config.runtime.state_dir).root
            if not state_dir.exists():
                logger.warning(
                    f"Skipping fleet live-count for {name_with_owner}: state_dir not "
                    f"recorded and derived state_dir {state_dir} does not exist"
                )
                skipped_repos.append(name_with_owner)
                continue

        if repo_config.fleet.retired:
            continue

        yield name_with_owner, repo_root, state_dir, repo_config


def count_fleet_live_sessions(
    fleet_dir_override: str | None,
) -> tuple[int, list[str]]:
    total_live_count, _totals_by_kind, skipped_repos = (
        count_fleet_live_sessions_with_adapter_kinds(fleet_dir_override)
    )
    return total_live_count, skipped_repos


def count_fleet_live_reviews(
    fleet_dir_override: str | None,
) -> tuple[int, list[str]]:
    from .live_session_count import REVIEW_LANE, count_live_sessions, read_fleet_census_state

    total_live_count = 0
    skipped_repos: list[str] = []

    for _name, repo_root, state_dir, repo_config in _iter_registered_repo_contexts(
        fleet_dir_override, skipped_repos
    ):
        reviews_dir = layout.resolve_state_child(
            repo_config.review_dispatch.reviews_dir,
            repo_root=repo_root,
            default=layout.reviews_dir_default(state_dir),
        )
        if not reviews_dir.exists():
            continue
        state_file = layout.state_file_path(state_dir)
        snapshot = read_fleet_census_state(state_file, _name)
        if snapshot is None:
            skipped_repos.append(_name)
            state_file = None
        total_live_count += count_live_sessions(
            reviews_dir,
            state_file,
            REVIEW_LANE,
            state_snapshot=snapshot,
        )

    return total_live_count, skipped_repos


def registered_state_dirs(fleet_dir_override: str | None) -> tuple[Path, ...]:
    registry = read_fleet_registry(fleet_dir_override)
    return tuple(repo.state_dir for repo in registry.repos if repo.state_dir is not None)


FleetLock = ByteRangeFileLock


def try_acquire_fleet_lock(fleet_dir_override: str | None) -> FleetLock | None:
    try:
        lock_path = layout.fleet_lock_path(override=fleet_dir_override)

        thread_lock = _fleet_thread_lock_for(lock_path)
        if not thread_lock.acquire(blocking=False):
            return None
        try:
            return try_acquire_byte_range_lock(lock_path)
        finally:
            thread_lock.release()
    except OSError:
        return None


def count_fleet_runners(
    fleet_dir_override: str | None,
    runtime: RuntimeConfig | None = None,
) -> tuple[int, int, list[str]]:
    fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)
    registry = FleetRegistry.from_mapping(
        _load_registry(fleet_json_path),
        path=fleet_json_path,
        fleet_dir_override=fleet_dir_override,
    )

    total_runners = 0
    total_busy_runners = 0
    skipped_repos: list[str] = []

    for repo in registry.repos:
        name_with_owner = repo.key
        if repo.repo_root is None:
            continue

        repo_root = repo.repo_root

        if not repo_root.exists():
            logger.warning(
                f"Skipping fleet runner-count for {name_with_owner}: repo_root {repo_root} does not exist"
            )
            skipped_repos.append(name_with_owner)
            continue

        if not (repo_root / ".git").exists():
            logger.warning(
                f"Skipping fleet runner-count for {name_with_owner}: repo_root {repo_root} is not a git worktree"
            )
            skipped_repos.append(name_with_owner)
            continue

        config = repo.load_config()
        repo_config: OrchestratorConfig | None
        if isinstance(config, Unresolved):
            exc = config.error if config.error is not None else config.detail
            logger.debug(
                "fleet runner-count for %s: layered config unreadable (%s); "
                "treating as a GitHub repo",
                name_with_owner,
                exc,
            )
            repo_config = None
        else:
            repo_config = config
        if repo_config is not None and repo_config.local_issues.enabled:
            continue

        try:
            repo_gh = GitHub(repo_root=repo_root, runtime=runtime)
        except GitHubError:
            logger.warning(
                f"Skipping fleet runner-count for {name_with_owner}: failed to create GitHub client"
            )
            skipped_repos.append(name_with_owner)
            continue

        try:
            runners_data = repo_gh.self_hosted_runners()
            runners = runners_data.get("runners", []) if runners_data else []
            total_runners += len(runners)
            total_busy_runners += sum(1 for r in runners if r.get("busy") is True)
        except (GitHubError, Exception) as exc:
            logger.warning(
                f"Skipping fleet runner-count for {name_with_owner}: failed to query runners: {exc}"
            )
            skipped_repos.append(name_with_owner)
            continue

    return total_runners, total_busy_runners, skipped_repos


def _repo_name_segment(name_with_owner: str) -> str:
    parts = str(name_with_owner).rsplit("/", 1)
    return parts[1] if len(parts) == 2 else str(name_with_owner)


def managed_repo_names(fleet_dir_override: str | None) -> frozenset[str]:
    registry = read_fleet_registry(fleet_dir_override)
    keys = [repo.key for repo in registry.repos if not repo.read_retired()]
    keys.extend(registry.malformed_keys)
    return frozenset(_repo_name_segment(key) for key in keys)


def managed_repo_roots(fleet_dir_override: str | None) -> Mapping[str, Path]:
    registry = read_fleet_registry(fleet_dir_override)
    roots: dict[str, Path] = {}
    owners_by_name: dict[str, str] = {}
    for repo in registry.repos:
        if repo.read_retired() or repo.repo_root is None:
            continue
        name = _repo_name_segment(repo.key)
        existing_owner = owners_by_name.get(name)
        if existing_owner is not None and existing_owner != repo.key:
            logger.warning(
                "managed_repo_roots: repo-name collision on %r -- %r and %r "
                "both map to this name; keeping %r, dropping %r's root from "
                "the cross-repo gate's sibling search entirely.",
                name,
                existing_owner,
                repo.key,
                existing_owner,
                repo.key,
            )
            continue
        owners_by_name[name] = repo.key
        roots[name] = repo.repo_root
    return MappingProxyType(roots)
