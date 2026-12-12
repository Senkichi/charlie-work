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
from .global_config import load_layered_config
from .file_lock import ByteRangeFileLock, try_acquire_byte_range_lock
from .fleet_paths import warn_fleet_dir_virtualization_on_write

# Deliberate re-export (issue #2764): the one-walk fleet counter is extracted
# to its own domain module; its public name stays reachable (and patchable)
# through ``charlie_work.fleet_registry`` for every consumer and test that
# late-binds to this module.
from .fleet_live_counts import count_fleet_live_sessions_with_adapter_kinds
from .github import GitHub, GitHubError, GitHubLike
from .paths import RepoNotFoundError, RuntimePaths, find_repo_root, runtime_paths
from . import repo_retirement as _retirement
from .safe_path import contains
from .state import save_state, state_lock

if TYPE_CHECKING:
    from .config import OrchestratorConfig, RuntimeConfig

logger = logging.getLogger(__name__)


def _get_temp_dir() -> str:
    """Return the system temp directory path (issue #1372).

    This is a thin wrapper around ``tempfile.gettempdir()`` that exists so
    tests can monkeypatch ``fleet_registry._get_temp_dir`` to redirect the
    temp-dir containment check without patching the global ``tempfile``
    module — which would break every test that calls
    ``tempfile.mkdtemp()`` / ``NamedTemporaryFile`` (they resolve the temp
    dir via ``gettempdir()`` and a redirected target may not exist on disk).
    """
    return tempfile.gettempdir()


# Intra-process serialization for try_acquire_fleet_lock.
#
# File locks (msvcrt.locking / fcntl.flock) serialize across PROCESSES, but
# byte-range file locks are owned by the process, not the thread — two threads
# in the SAME process may not be serialized by the file lock alone. A per-path
# threading.Lock, acquired before the file lock attempt, restores deterministic
# intra-process serialization.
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
    """Return an empty fleet registry dict."""
    return {"version": FLEET_REGISTRY_VERSION, "repos": {}}


def _load_registry(fleet_json_path: Path) -> dict[str, Any]:
    """Load the fleet registry from disk, returning an empty registry if missing.

    This is a local loader for fleet.json specifically — it does not use
    state.load_state because that assumes the state.json schema.
    """
    if not fleet_json_path.exists():
        return _empty_registry()
    try:
        with fleet_json_path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, OSError):
        # Corrupt registry — start fresh (best-effort, same as state.py)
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


def _well_formed_entries(repos: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Registry entries that are JSON objects; warn once for each one that is not."""
    entries: dict[str, dict[str, Any]] = {}
    for key, entry in repos.items():
        if isinstance(entry, dict):
            entries[key] = entry
        else:
            logger.warning(
                "fleet registry entry %r is not a JSON object (%s); skipping it",
                key,
                type(entry).__name__,
            )
    return entries


def _select_repos(
    registry: dict[str, Any],
    repos: tuple[str, ...] | None,
) -> list[tuple[str, dict[str, Any]]]:
    """Select and order repos for a fleet pass.

    Explicit selections keep their requested order; otherwise repos sort by
    oldest ``last_seen`` first.
    """
    repos_map = _well_formed_entries(registry.get("repos", {}))
    if repos:
        # Explicit subset: use exactly the given keys in the given order
        # Skip keys that don't exist in the registry
        selected = [(key, repos_map[key]) for key in repos if key in repos_map]
    else:
        # All repos: sort by oldest last_seen first
        all_repos = list(repos_map.items())

        # Sort by last_seen ascending (oldest first)
        # Repos without last_seen go last (treated as newest)
        def last_seen_key(item: tuple[str, dict[str, Any]]) -> tuple[bool, str]:
            key, entry = item
            last_seen = entry.get("last_seen", "")
            # Repos with last_seen sort before those without
            # (False < True, so False comes first)
            has_last_seen = last_seen != ""
            return (not has_last_seen, last_seen)

        selected = sorted(all_repos, key=last_seen_key)
    _retirement.mark_selection_retired(selected)
    return selected


def _resolved_canonical_root(path: Path) -> Path | None:
    """Return the shared main worktree root for *path*, or ``None`` if not a git repo.

    Wraps :func:`find_repo_root` so callers can distinguish "this path is a
    live git worktree (here is its canonical root)" from "this path is no
    longer a git repo" without handling :class:`RepoNotFoundError` at every
    call site.  Used by :func:`touch_repo`'s sibling-clone repoint guard
    (issue #1376).
    """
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
    """Register or update a repo in the fleet registry.

    Resolves nameWithOwner via gh repo view, then creates or updates the
    registry entry with:
    - repo_root (updated if moved)
    - name_with_owner (key)
    - config_path
    - state_dir
    - first_seen (set on create only)
    - last_seen (always bumped)

    If gh repo view fails (offline, not a GitHub repo, gh missing), the
    registration is silently skipped — the command proceeds normally and
    the registry is not updated for that invocation (errors-as-values invariant).

    When ``dry_run`` is True, the registry is read but never written: the
    entry is not created, updated, or bumped. This prevents a ``--dry-run``
    command run from a worktree from repointing the fleet's registry entry
    for that repo at the worktree path (issue #618).

    Args:
        fleet_dir_override: Optional override for the fleet directory path.
        repo_root: The repository root path.
        paths: The RuntimePaths for this repo.
        gh: The GitHub client instance.
        dry_run: If True, skip the registry write entirely.

    Returns:
        The updated registry dict (or the unchanged registry if registration
        was skipped due to gh error or dry-run).
    """
    # Resolve nameWithOwner — best-effort, skip on failure
    try:
        name_with_owner = gh.name_with_owner()
    except GitHubError as exc:
        logger.debug(f"Skipping fleet registration: gh repo view failed: {exc}")
        # Return the current registry unchanged (or empty if missing)
        fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)
        return _load_registry(fleet_json_path)

    fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)

    # Issue #618: in dry-run the registry must not be mutated. Running a
    # --dry-run command from a worktree would otherwise repoint the fleet's
    # registry entry for this repo at the worktree path, and bump last_seen
    # so the real repo root looks stale. Return the current registry unchanged.
    if dry_run:
        return _load_registry(fleet_json_path)

    # Issue #1372: refuse to persist an entry whose repo_root resolves under
    # the system temp directory. A repo that genuinely lives under %TEMP% is
    # not a fleet lane — test fixtures and ad-hoc CLI invocations from pytest
    # tmp_path land here, and persisting them pollutes the live registry with
    # phantom entries whose paths vanish after the test run. This is
    # defense-in-depth independent of test hygiene: the containment idiom
    # (resolve both sides, then equality or is_relative_to) mirrors
    # ci_fleet's safe_path so a junction under temp cannot sneak through.
    #
    # The temp root is resolved through the module-level ``_get_temp_dir()``
    # helper rather than a bare ``tempfile.gettempdir()`` call so tests can
    # monkeypatch ``fleet_registry._get_temp_dir`` without patching the global
    # ``tempfile`` module (which would break every test that calls
    # ``tempfile.mkdtemp()`` / ``NamedTemporaryFile``).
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

    # Issue #624: a virtualized fleet dir forks a private copy on this write,
    # so registering a repo would land where the fleet supervisor never reads.
    # Warn before the write; never block it.
    warn_fleet_dir_virtualization_on_write(fleet_json_path.parent, context="writing fleet.json")

    # Ensure fleet directory exists before locking
    fleet_json_path.parent.mkdir(parents=True, exist_ok=True)

    with state_lock(fleet_json_path):
        data = _load_registry(fleet_json_path)
        repos = data.setdefault("repos", {})

        entry = repos.get(name_with_owner, {})

        # Build/update the entry
        now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        # Preserve first_seen if this is the same repo (same nameWithOwner), even if repo_root changed
        # This handles the "moved repo" case from the acceptance criteria
        updated_entry = {
            "repo_root": str(repo_root),
            "name_with_owner": name_with_owner,
            "config_path": str(repo_root / DEFAULT_CONFIG_FILENAME),
            "state_dir": str(paths.root),
            "first_seen": entry.get("first_seen", now) if entry else now,
            "last_seen": now,
        }

        # Issue #1376: do not let a sibling clone repoint the canonical
        # registry entry.  An unguarded command (merge-check, status,
        # tripwire ack, ship-it, why-charlie-hate, ...) run from a sibling
        # clone reaches touch_repo with the clone's own repo_root; blindly
        # overwriting repo_root would point the fleet registry at the clone,
        # and a subsequent verdict / merge-authorize / unescalate run from
        # the TRUE canonical repo would then be *refused* by
        # ``_assert_not_sibling_clone`` (the guard compares against a
        # registry that now names the clone as canonical -- the refusal
        # inverts and blocks the legitimate canonical repo instead of the
        # sibling clone).  When the existing entry's repo_root is still a
        # live git worktree whose canonical root differs from the incoming
        # one, this is a sibling clone, not a moved repo -- the moved-repo
        # case has the old root gone or no longer a git repo, so
        # ``_resolved_canonical_root`` returns ``None`` and the repoint is
        # allowed.  Keep the canonical repo_root / state_dir / config_path
        # and bump ``last_seen`` only.  Cross-references #1372 (same week's
        # registry-pollution issue: both are "operator/test context leaks
        # into the live fleet registry surface" defects).
        existing_root_str = entry.get("repo_root") if entry else None
        # Cheap string-equality short-circuit (issue #1376 round-2 review):
        # the steady-state case -- the canonical repo touching its own
        # already-registered entry with the same ``repo_root`` string --
        # is by far the most common path (nearly every CLI invocation).
        # Skip the git-subprocess resolution in that case so the
        # fleet-wide ``state_lock`` is not held across 2-3 ``git`` calls
        # for a repoint that cannot be happening.  Only when the incoming
        # ``repo_root`` string actually differs from the registered one do
        # we pay for ``_resolved_canonical_root`` to distinguish a sibling
        # clone (old root still live) from a moved repo (old root gone).
        # The short-circuit is safe as a *filter*: a false "differ"
        # (strings differ but paths are canonically the same) falls
        # through to the expensive but correct resolution, which is the
        # original behavior -- never a regression.  A false "equal" is
        # impossible because the stored value is itself ``str(repo_root)``
        # from a prior write (line above), so equal strings mean the same
        # path was registered.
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
    """Yield ``(name_with_owner, repo_root, state_dir, repo_config)`` per registered repo.

    The shared per-repo resolution the fleet walkers all use:
    ``count_fleet_live_sessions`` (via the combined walker it wraps),
    ``count_fleet_live_reviews`` and ``main_sync._run_pass``. A repo that
    cannot be resolved is appended to ``skipped_repos`` (the caller's
    operator-visibility list) and not yielded: ``repo_root`` missing or not a
    git worktree, the recorded or derived ``state_dir`` missing, or a config
    load failure (missing/unreadable/malformed/invalid). An absent, null or
    blank recorded ``state_dir`` is derived as
    ``runtime_paths(repo_root, repo_config.runtime.state_dir).root`` -- the
    value ``touch_repo`` records -- never the process cwd. Entries with no
    ``repo_root`` are ignored without being reported.
    """
    fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)
    data = _load_registry(fleet_json_path)
    repos = _well_formed_entries(data.get("repos", {}))

    for name_with_owner, entry in repos.items():
        repo_root_str = entry.get("repo_root")
        if not repo_root_str:
            continue

        repo_root = Path(repo_root_str)

        # Skip if repo_root no longer exists
        if not repo_root.exists():
            logger.warning(
                f"Skipping fleet live-count for {name_with_owner}: repo_root {repo_root} does not exist"
            )
            skipped_repos.append(name_with_owner)
            continue

        # Skip if not a git worktree (basic sanity check)
        if not (repo_root / ".git").exists():
            logger.warning(
                f"Skipping fleet live-count for {name_with_owner}: repo_root {repo_root} is not a git worktree"
            )
            skipped_repos.append(name_with_owner)
            continue

        # The registry's state_dir is the .var/charlie-work root for that repo.
        # A recorded value is checked before the config load, as before. An
        # absent, null or blank value is NOT the cwd: it is derived below from
        # repo_root and the repo's config, the same value touch_repo records.
        state_dir_str = entry.get("state_dir")
        state_dir: Path | None = None
        if state_dir_str:
            state_dir = Path(state_dir_str)
            if not state_dir.exists():
                logger.warning(
                    f"Skipping fleet live-count for {name_with_owner}: state_dir {state_dir} does not exist"
                )
                skipped_repos.append(name_with_owner)
                continue

        # Resolve dirs from the repo's effective layered config.
        # The registry's state_dir is the resolved state root, but the repo's
        # per-repo orchestrator.config.yaml may not declare devin.sessions_dir
        # (or review_dispatch.reviews_dir); the fleet-wide <fleet_dir>/config.yaml
        # layer is also allowed to set them (known_config_sections() includes
        # "devin"). Use load_layered_config so both layers are merged and an
        # explicit override is resolved against repo_root via the single
        # sentinel resolver in layout.py.
        try:
            repo_config = load_layered_config(
                repo_root,
                _retirement.entry_config_path(repo_root, entry),
                fleet_dir_override=fleet_dir_override,
            )
        except Exception as exc:  # noqa: BLE001 - containment is deliberate
            logger.warning(
                f"Skipping fleet live-count for {name_with_owner}: "
                f"failed to load repo config for {repo_root}: {exc}"
            )
            skipped_repos.append(name_with_owner)
            continue

        if state_dir is None:
            # Derive rather than skip: skipping a repo here fails open (its
            # live Workers stop reserving fleet budget and main-sync stops
            # syncing it). Skip and report only if the derived dir is missing.
            state_dir = runtime_paths(repo_root, repo_config.runtime.state_dir).root
            if not state_dir.exists():
                logger.warning(
                    f"Skipping fleet live-count for {name_with_owner}: state_dir not "
                    f"recorded and derived state_dir {state_dir} does not exist"
                )
                skipped_repos.append(name_with_owner)
                continue

        # Issue #2754: a retired repo is out of the fleet. Its live work is
        # winding down in its own lane, and this is the one place where the
        # skip changes a count: the fleet-wide session/review caps stop
        # reserving budget for it, freeing those slots for active repos.
        # Counting a non-quiescent retired repo's work here instead is a
        # behaviour change for the operator to decide -- pinned by
        # test_non_quiescent_retired_repo_is_excluded_from_fleet_caps.
        if repo_config.fleet.retired:
            continue

        yield name_with_owner, repo_root, state_dir, repo_config


def count_fleet_live_sessions(
    fleet_dir_override: str | None,
) -> tuple[int, list[str]]:
    """Count live worker sessions across all registered repos in the fleet.

    Reads the fleet registry, iterates over each registered repo, resolves its
    sessions_dir, and counts live workers. Tolerates per-repo problems by
    skipping them and returning a list of skipped repo keys for operator
    visibility.

    Thin wrapper over
    :func:`fleet_live_counts.count_fleet_live_sessions_with_adapter_kinds`
    (issue #2764): the total half of its one registry walk. Each repo
    contributes
    ``live_session_count.count_live_sessions_with_adapter_kinds(sessions_dir,
    state_file, WORKER_LANE)`` -- the SAME single sidecar pass plus liveness
    rule the per-repo ``dispatch.max_concurrent_sessions`` cap uses (sidecar
    ``is_alive`` plus the ghost-worker corroboration against the repo's
    ``state.json``, issue #343), so the fleet and per-repo caps cannot
    disagree about what "live" means (issue #2230: before this, the fleet
    count walked sidecars only and a ghost -- a dispatched issue whose
    worker_pid is alive but whose sidecar is gone -- was invisible to it).

    Args:
        fleet_dir_override: Optional override for the fleet directory path.

    Returns:
        A tuple of (total_live_count, skipped_repos) where skipped_repos is a
        list of name_with_owner keys for any of:
        - repo_root missing or not a git worktree,
        - state_dir missing,
        - config load failure (missing/unreadable/malformed/invalid), or
        - resolved sessions_dir missing.
    """
    total_live_count, _totals_by_kind, skipped_repos = (
        count_fleet_live_sessions_with_adapter_kinds(fleet_dir_override)
    )
    return total_live_count, skipped_repos


def count_fleet_live_reviews(
    fleet_dir_override: str | None,
) -> tuple[int, list[str]]:
    """Count live reviewer sessions across all registered repos in the fleet.

    The review-lane twin of :func:`count_fleet_live_sessions` (issue #2084):
    same registry walk and per-repo skip semantics, but each repo contributes
    ``live_session_count.count_live_sessions(reviews_dir, state_file,
    REVIEW_LANE)`` -- the SAME liveness rule the per-repo
    ``max_concurrent_reviews`` cap uses
    (sidecar ``is_alive`` plus the ghost-reviewer corroboration against the
    repo's ``state.json``), so the fleet and per-repo caps cannot disagree
    about what "live" means.

    Unlike the worker count, a missing ``reviews_dir`` is NOT a skip: it is
    only created by a repo's first reviewer launch, so its absence means zero
    live reviewers (a review-disabled repo), not an unreadable repo.

    Returns ``(total_live_count, skipped_repos)``; ``skipped_repos`` holds the
    repos ``_iter_registered_repo_contexts`` could not resolve.
    """
    # Imported at the one call site so fleet_registry's module-load graph is
    # unchanged for every worker-lane consumer.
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
        # Lock-free census read (issue #3141): this walk runs under the
        # fleet launch lock, so it must not queue on another repo's state
        # lock -- a long hold there used to freeze every other lane's
        # launch gate silently for the whole hold. An unreadable state file
        # marks the repo skipped (warning + event from
        # read_fleet_census_state): its live sidecars still count, but ghost
        # corroboration is skipped rather than silently counting 0.
        state_file = layout.state_file_path(state_dir)
        snapshot = read_fleet_census_state(state_file, _name)
        if snapshot is None:
            skipped_repos.append(_name)
            state_file = None  # sidecars only -- no state to corroborate against
        total_live_count += count_live_sessions(
            reviews_dir,
            state_file,
            REVIEW_LANE,
            state_snapshot=snapshot,
        )

    return total_live_count, skipped_repos


def registered_state_dirs(fleet_dir_override: str | None) -> tuple[Path, ...]:
    """Return every registered repo's resolved ``state_dir`` (best-effort).

    Read-only consumer of the same fleet.json registry
    ``count_fleet_live_sessions`` walks, for callers that need the set of
    orchestrator-managed state roots on this host (e.g. ``host_load``'s
    orchestrator-attribution scope, issue #1943). Entries with a missing or
    blank ``state_dir`` are skipped; a missing or corrupt registry yields an
    empty tuple. The result is additive scope data, not load-bearing state --
    a stale or vanished repo path simply matches nothing.
    """
    data = _load_registry(layout.fleet_registry_path(override=fleet_dir_override))
    out: list[Path] = []
    for entry in data.get("repos", {}).values():
        if not isinstance(entry, dict):
            continue
        raw = entry.get("state_dir")
        if raw:
            out.append(Path(str(raw)))
    return tuple(out)


FleetLock = ByteRangeFileLock


def try_acquire_fleet_lock(fleet_dir_override: str | None) -> FleetLock | None:
    """Try to acquire the fleet-wide dispatch lock non-blocking.

    Returns a ``FleetLock`` if acquired; ``None`` if another process (or thread)
    holds it. Never raises. The lock is held across the read→dispatch window so
    that independently-running supervised loops cannot over-dispatch against a
    shared fleet-wide cap.
    """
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
    """Count fleet-wide runners across all registered repos.

    Reads the fleet registry, iterates over each registered repo, and counts
    total and busy runners using the GitHub API. Tolerates vanished/moved repo dirs
    by skipping them and returning a list of skipped repo keys for operator visibility.

    Returns:
        A tuple of (total_runners, total_busy_runners, skipped_repos) where
        skipped_repos is a list of name_with_owner keys whose repo_root no longer
        exists or is not a git worktree.
    """
    fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)
    data = _load_registry(fleet_json_path)
    repos = _well_formed_entries(data.get("repos", {}))

    total_runners = 0
    total_busy_runners = 0
    skipped_repos: list[str] = []

    for name_with_owner, entry in repos.items():
        repo_root_str = entry.get("repo_root")
        if not repo_root_str:
            continue

        repo_root = Path(repo_root_str)

        # Skip if repo_root no longer exists
        if not repo_root.exists():
            logger.warning(
                f"Skipping fleet runner-count for {name_with_owner}: repo_root {repo_root} does not exist"
            )
            skipped_repos.append(name_with_owner)
            continue

        # Skip if not a git worktree (basic sanity check)
        if not (repo_root / ".git").exists():
            logger.warning(
                f"Skipping fleet runner-count for {name_with_owner}: repo_root {repo_root} is not a git worktree"
            )
            skipped_repos.append(name_with_owner)
            continue

        # Issue #1702: a repo whose config enables the local-file issue
        # source has no GitHub remote, so it has no self-hosted runners to
        # count. Contribute (0, 0) without a client call, a warning, or a
        # skipped_repos entry — skipped_repos exists for repos that *could
        # not* be counted, and a permanent entry for a healthy repo trains
        # the operator to ignore the list. The discriminator is the repo's
        # config (``local_issues.enabled``), not the ``local/`` name prefix
        # LocalFileGitHub synthesizes — matching on the string form would be
        # a second, drifting source of truth. Resolve the config the way the
        # fleet loop does for that repo: load_layered_config with the
        # fleet's global layer, because a bare load_config on the repo path
        # can return defaults that read as "disabled" when the knob lives in
        # the fleet layer.
        repo_config: OrchestratorConfig | None
        try:
            repo_config = load_layered_config(
                repo_root,
                _retirement.entry_config_path(repo_root, entry),
                fleet_dir_override=fleet_dir_override,
            )
        except Exception as exc:  # noqa: BLE001 - deliberate fallback
            # An unreadable config cannot prove the repo is local, so fall
            # through to the GitHub path below: its own failure handling
            # lands the repo in skipped_repos, which is the honest outcome
            # for a repo we could not classify. Skipping here on the same
            # evidence would add a new skip reason for GitHub repos whose
            # runner query does not depend on config at all.
            logger.debug(
                "fleet runner-count for %s: layered config unreadable (%s); "
                "treating as a GitHub repo",
                name_with_owner,
                exc,
            )
            repo_config = None
        if repo_config is not None and repo_config.local_issues.enabled:
            continue

        # Create a GitHub client for this repo
        try:
            repo_gh = GitHub(repo_root=repo_root, runtime=runtime)
        except GitHubError:
            logger.warning(
                f"Skipping fleet runner-count for {name_with_owner}: failed to create GitHub client"
            )
            skipped_repos.append(name_with_owner)
            continue

        # Query runners for this repo
        try:
            runners_data = repo_gh.run(
                ["api", "repos/{owner}/{repo}/actions/runners"], json_output=True
            )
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
    """Return the repo-name segment of an ``owner/repo`` registry key.

    Shared by :func:`managed_repo_names` and :func:`managed_repo_roots` so
    the two functions extract a repo's name identically by construction —
    a repo present in one is keyed the same way in the other.
    """
    parts = str(name_with_owner).rsplit("/", 1)
    return parts[1] if len(parts) == 2 else str(name_with_owner)


def managed_repo_names(fleet_dir_override: str | None) -> frozenset[str]:
    """Return the set of repo names managed by the fleet.

    Each entry in the fleet registry is keyed by ``owner/repo`` (the
    ``nameWithOwner`` from ``gh repo view``).  This function extracts the
    repo-name segment (the part after the last ``/``) from every registered
    entry, returning a frozen set suitable for membership checks.

    Derived from the fleet registry on disk — never a hardcoded list — so
    the cross-repo scope gate (issue #1244) tracks the fleet's actual
    managed repos rather than a brittle hand-maintained set.  An empty
    fleet registry (single-repo deployment, fresh install, corrupt file)
    returns an empty set; callers must treat that as "no other managed
    repos to check" and pass the gate, not as "block everything."
    """
    fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)
    data = _load_registry(fleet_json_path)
    repos = _retirement.active_registry_repos(data.get("repos", {}))
    return frozenset(_repo_name_segment(name) for name in repos)


def managed_repo_roots(fleet_dir_override: str | None) -> Mapping[str, Path]:
    """Return ``{repo_name: repo_root}`` for every repo managed by the fleet.

    Mirrors :func:`managed_repo_names`'s name extraction (the shared
    ``_repo_name_segment`` helper) but keeps each entry's ``repo_root``
    alongside its name — the cross-repo gate's positive-evidence check
    (issues #1757, #1758) needs to check a missing path's existence under a
    *sibling* repo's actual filesystem root, not just know that the
    sibling's name is managed.

    Derived from the fleet registry on disk — never a hardcoded list — so
    it tracks the fleet's actual managed repos exactly like
    ``managed_repo_names`` does. An entry with no recorded ``repo_root``
    (should not happen in practice — ``touch_repo`` always writes one) is
    skipped rather than mapping the name to a placeholder path that could
    spuriously "contain" every relative candidate.

    Two entries whose ``owner/repo`` keys share the same repo-name segment
    (``ownerA/foo`` and ``ownerB/foo``) collapse to one dict key; unlike
    :func:`managed_repo_names` (a set, where the collapse is lossless), one
    of the two roots here is silently dropped and never searched by the
    cross-repo gate. A collision is logged (review finding 7) so it is at
    least observable; the fix for a fleet that legitimately manages two
    same-named repos under different owners is to key the cross-repo
    search by the full ``owner/repo`` instead, which is a larger,
    cross-module change tracked separately. Returns a read-only
    :class:`~types.MappingProxyType` — like ``managed_repo_names``'s
    ``frozenset``, callers must not expect to mutate the fleet's view of
    its own managed repos.
    """
    fleet_json_path = layout.fleet_registry_path(override=fleet_dir_override)
    data = _load_registry(fleet_json_path)
    repos = _well_formed_entries(_retirement.active_registry_repos(data.get("repos", {})))
    roots: dict[str, Path] = {}
    owners_by_name: dict[str, str] = {}
    for name_with_owner, entry in repos.items():
        repo_root_str = entry.get("repo_root")
        if not repo_root_str:
            continue
        name = _repo_name_segment(name_with_owner)
        existing_owner = owners_by_name.get(name)
        if existing_owner is not None and existing_owner != name_with_owner:
            logger.warning(
                "managed_repo_roots: repo-name collision on %r -- %r and %r "
                "both map to this name; keeping %r, dropping %r's root from "
                "the cross-repo gate's sibling search entirely.",
                name,
                existing_owner,
                name_with_owner,
                existing_owner,
                name_with_owner,
            )
            continue
        owners_by_name[name] = name_with_owner
        roots[name] = Path(repo_root_str)
    return MappingProxyType(roots)
