from __future__ import annotations

import logging
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import OrchestratorConfig
    from .registered_repos import RegisteredRepo

logger = logging.getLogger(__name__)


def _names_from(label: object, load: Callable[[], OrchestratorConfig]) -> tuple[str, ...]:
    from .env_sanitize import provider_api_key_env_vars

    try:
        return provider_api_key_env_vars(load())
    except Exception as exc:
        logger.warning(
            "env strip: skipped %s, its provider key names stay in listener environments: %s",
            label,
            type(exc).__name__,
        )
        return ()


def _registered_repos(fleet_dir_override: str | None) -> tuple[RegisteredRepo, ...]:
    from . import layout
    from .fleet_registry import RegistryLoad, read_fleet_registry

    registry_path = layout.fleet_registry_path(override=fleet_dir_override)
    try:
        registry = read_fleet_registry(fleet_dir_override)
        for key in registry.malformed_keys:
            logger.warning(
                "env strip: skipped %s, its provider key names stay in listener "
                "environments: entry is not a JSON object",
                key,
            )
        if not registry.repos and registry.load is not RegistryLoad.MISSING:
            logger.warning(
                "env strip: %s lists no repos, so repo-level provider key names "
                "stay in listener environments",
                registry.path,
            )
        return registry.repos
    except Exception as exc:
        logger.warning(
            "env strip: skipped %s, repo-level provider key names stay in listener "
            "environments: %s",
            registry_path,
            type(exc).__name__,
        )
        return ()


def _load_repo_config(repo: RegisteredRepo) -> OrchestratorConfig:
    from .fleet_registry import Unresolved

    if repo.repo_root is None:
        raise FileNotFoundError("repo_root not recorded")
    if not repo.repo_root.exists():
        raise FileNotFoundError(repo.repo_root)
    if repo.config_path is not None and not repo.config_path.exists():
        raise FileNotFoundError(repo.config_path)
    config = repo.load_config()
    if isinstance(config, Unresolved):
        if config.error is not None:
            raise config.error
        raise NotADirectoryError(config.detail)
    return config


def fleet_provider_key_names(fleet_dir_override: str | None = None) -> frozenset[str]:
    from . import layout
    from .config import load_config

    global_path = layout.global_config_path(override=fleet_dir_override)
    names = set(_names_from(global_path, partial(load_config, global_path)))

    for repo in _registered_repos(fleet_dir_override):
        names.update(_names_from(repo.key, partial(_load_repo_config, repo)))
    return frozenset(names)
