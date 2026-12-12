"""The typed, read-only view of the fleet registry."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from . import layout, repo_retirement
from .config import OrchestratorConfig
from .global_config import load_layered_config

ConfigLoader = Callable[..., OrchestratorConfig]

logger = logging.getLogger(__name__)
_fleet_registry_logger = logging.getLogger("charlie_work.fleet_registry")


class RegistryLoad(StrEnum):
    OK = "ok"
    EMPTY = "empty"
    MISSING = "missing"
    UNREADABLE = "unreadable"


class UnresolvedReason(StrEnum):
    NO_REPO_ROOT = "no_repo_root"
    REPO_ROOT_MISSING = "repo_root_missing"
    CONFIG_ERROR = "config_error"


@dataclass(frozen=True)
class Unresolved:
    reason: UnresolvedReason
    detail: str
    error: Exception | None = field(default=None, compare=False)


@dataclass(frozen=True)
class RegisteredRepo:
    key: str
    repo_root: Path | None
    state_dir: Path | None
    config_path: Path | None
    recorded_retired: bool
    last_seen: str
    fleet_dir_override: str | None

    def load_config(
        self, *, load: ConfigLoader = load_layered_config
    ) -> OrchestratorConfig | Unresolved:
        """Load this repo's layered config, or report why it cannot be loaded."""
        if self.repo_root is None:
            return Unresolved(UnresolvedReason.NO_REPO_ROOT, "repo_root not recorded")
        if not self.repo_root.is_dir():
            return Unresolved(UnresolvedReason.REPO_ROOT_MISSING, str(self.repo_root))
        try:
            return load(
                self.repo_root,
                self.config_path,
                fleet_dir_override=self.fleet_dir_override,
            )
        except Exception as exc:
            return Unresolved(
                UnresolvedReason.CONFIG_ERROR,
                f"{type(exc).__name__}: {exc}",
                exc,
            )

    def read_retired(self) -> bool:
        """Read retirement from the repo config, preserving the recorded fallback."""
        if self.repo_root is None:
            return False
        state = repo_retirement.repo_retirement_state(self.repo_root, self.config_path)
        if state is not None:
            return state
        return self.recorded_retired


@dataclass(frozen=True)
class FleetRegistry:
    path: Path
    load: RegistryLoad
    detail: str
    repos: tuple[RegisteredRepo, ...]
    malformed_keys: tuple[str, ...] = ()

    @classmethod
    def from_mapping(
        cls,
        data: object,
        *,
        path: Path,
        fleet_dir_override: str | None,
    ) -> FleetRegistry:
        """Build the typed registry from one parsed JSON value."""
        if not isinstance(data, dict):
            return cls(path, RegistryLoad.UNREADABLE, "top level is not a mapping", ())
        if "repos" not in data:
            return cls(path, RegistryLoad.EMPTY, "", ())
        raw_repos = data["repos"]
        if not isinstance(raw_repos, dict):
            return cls(path, RegistryLoad.UNREADABLE, "repos is not a mapping", ())
        if not raw_repos:
            return cls(path, RegistryLoad.EMPTY, "", ())

        repos: list[RegisteredRepo] = []
        malformed_keys: list[str] = []
        for key, entry in raw_repos.items():
            if not isinstance(entry, dict):
                malformed_keys.append(key)
                _fleet_registry_logger.warning(
                    "fleet registry entry %r is not a JSON object (%s); skipping it",
                    key,
                    type(entry).__name__,
                )
                continue
            repo_root_value = entry.get("repo_root")
            repo_root = Path(str(repo_root_value)) if repo_root_value else None
            state_dir_value = entry.get("state_dir")
            state_dir = Path(str(state_dir_value)) if state_dir_value else None
            config_path = (
                None if repo_root is None else repo_retirement.entry_config_path(repo_root, entry)
            )
            last_seen_value = entry.get("last_seen")
            repos.append(
                RegisteredRepo(
                    key=key,
                    repo_root=repo_root,
                    state_dir=state_dir,
                    config_path=config_path,
                    recorded_retired=bool(entry.get("retired", False)),
                    last_seen=last_seen_value if isinstance(last_seen_value, str) else "",
                    fleet_dir_override=fleet_dir_override,
                )
            )
        return cls(path, RegistryLoad.OK, "", tuple(repos), tuple(malformed_keys))

    def get(self, key: str) -> RegisteredRepo | None:
        """Return the first repo registered under *key*, if one is present."""
        for repo in self.repos:
            if repo.key == key:
                return repo
        return None

    def select(self, keys: tuple[str, ...] | None = None) -> tuple[RegisteredRepo, ...]:
        """Select repos explicitly, or all repos oldest-last-seen first."""
        if keys:
            selected: list[RegisteredRepo] = []
            for key in keys:
                repo = self.get(key)
                if repo is not None:
                    selected.append(repo)
            return tuple(selected)
        return tuple(sorted(self.repos, key=lambda repo: (repo.last_seen == "", repo.last_seen)))


def parse_registry(
    text: str | None,
    *,
    path: Path,
    fleet_dir_override: str | None,
    read_error: str | None = None,
) -> FleetRegistry:
    """Parse registry text into a typed registry without reading the filesystem."""
    if read_error is not None:
        return FleetRegistry(path, RegistryLoad.UNREADABLE, read_error, ())
    if text is None:
        return FleetRegistry(path, RegistryLoad.MISSING, "", ())
    try:
        data: object = json.loads(text)
    except json.JSONDecodeError as exc:
        return FleetRegistry(path, RegistryLoad.UNREADABLE, f"invalid JSON: {exc}", ())
    return FleetRegistry.from_mapping(data, path=path, fleet_dir_override=fleet_dir_override)


def read_fleet_registry(fleet_dir_override: str | None = None) -> FleetRegistry:
    """Read the fleet registry once, returning damage as a value."""
    path = layout.fleet_registry_path(override=fleet_dir_override)
    read_error: str | None = None
    text: str | None
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = None
    except Exception as exc:
        text = None
        read_error = f"{type(exc).__name__}: {exc}"
    registry = parse_registry(
        text,
        path=path,
        fleet_dir_override=fleet_dir_override,
        read_error=read_error,
    )
    if registry.load is RegistryLoad.UNREADABLE:
        logger.warning("fleet registry %s is unreadable: %s", path, registry.detail)
    return registry
