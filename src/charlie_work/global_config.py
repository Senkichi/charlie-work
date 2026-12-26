from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from collections.abc import Callable
from typing import Any, TypeVar

import yaml

from .config import (
    ConfigError,
    OrchestratorConfig,
    build_config_from_data,
    default_config_path,
    known_config_sections,
    load_config,
)
from . import layout
from .config_deprecations import emit_deprecated_key_reads, repo_state_path
from .config_validation import ConstructionError, host_wide_error, host_wide_sections
from .fleet_paths import fleet_dir

from .paths import RepoNotFoundError

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def config_layer_paths(
    repo_root: Path,
    explicit: Path | None = None,
    *,
    fleet_dir_override: str | None = None,
) -> tuple[tuple[str, Path], ...]:
    return (
        ("user-global", layout.global_config_path(override=fleet_dir_override)),
        ("repo", default_config_path(repo_root)) if explicit is None else ("repo", explicit),
    )


def describe_config_file(path: Path) -> str:
    try:
        return f"present bytes={path.stat().st_size}"
    except FileNotFoundError:
        return "absent"
    except OSError as exc:
        return f"UNREADABLE ({type(exc).__name__}: {exc})"


def _deep_merge(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        merged = dict(base)
        for key, value in override.items():
            merged[key] = _deep_merge(merged.get(key), value)
        return merged
    return override


def peek_runtime_state_dir(
    repo_root: Path,
    explicit: Path | None = None,
    *,
    fleet_dir_override: str | None = None,
) -> str:
    state_dir: Any = None
    for _layer, path in config_layer_paths(
        repo_root, explicit, fleet_dir_override=fleet_dir_override
    ):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else None
        except (OSError, yaml.YAMLError):
            continue
        if not isinstance(raw, dict):
            continue
        runtime = raw.get("runtime")
        if isinstance(runtime, dict) and "state_dir" in runtime:
            state_dir = runtime["state_dir"]
    return state_dir if isinstance(state_dir, str) else layout.DEFAULT_STATE_DIR


_AVIATOR_CONFIG = Path(".aviator") / "config.yml"
_AVIATOR_WARNED: set[Path] = set()


def warn_if_aviator_config_missing(config: OrchestratorConfig, repo_root: Path) -> bool:
    label = config.auto_merge.mergequeue_label
    if not label or (repo_root / _AVIATOR_CONFIG).is_file():
        return False
    key = repo_root.resolve()
    if key in _AVIATOR_WARNED:
        return False
    _AVIATOR_WARNED.add(key)
    logger.warning(
        "auto_merge.mergequeue_label=%r is set but %s has no %s; PRs handed to the merge "
        "queue will not be merged until that file exists",
        label,
        repo_root,
        _AVIATOR_CONFIG.as_posix(),
    )
    return True


def load_layered_config(
    repo_root: Path,
    explicit: Path | None = None,
    *,
    fleet_dir_override: str | None = None,
    require_global: bool = False,
) -> OrchestratorConfig:
    config = _load_layered_config(
        repo_root, explicit, fleet_dir_override=fleet_dir_override, require_global=require_global
    )
    warn_if_aviator_config_missing(config, repo_root)
    return config


def _load_layered_config(
    repo_root: Path,
    explicit: Path | None = None,
    *,
    fleet_dir_override: str | None = None,
    require_global: bool = False,
) -> OrchestratorConfig:
    layer_map = dict(
        config_layer_paths(repo_root, explicit, fleet_dir_override=fleet_dir_override)
    )
    global_config_path = layer_map["user-global"]
    repo_config_path = layer_map["repo"]
    global_exists = global_config_path.exists()
    if require_global and not global_exists:
        raise ConfigError(
            "global fleet config layer is required but was not readable: "
            f"{global_config_path} — {describe_config_file(global_config_path)}"
        )
    global_raw = (
        yaml.safe_load(global_config_path.read_text(encoding="utf-8")) if global_exists else {}
    )
    global_data = global_raw if isinstance(global_raw, dict) else {}
    if global_exists:
        try:
            emit_deprecated_key_reads(
                global_data,
                source_path=global_config_path,
                state_path=layout.state_file_path(fleet_dir(override=fleet_dir_override)),
            )
        except Exception:  # noqa: BLE001 — deprecation telemetry must never break config load
            logger.debug("config_key_deprecated_read emit failed for %s", global_config_path)

    logger.debug(
        "Layered config: global path=%s %s sections=%s; repo path=%s",
        global_config_path,
        describe_config_file(global_config_path),
        sorted(global_data) if global_data else "(none)",
        repo_config_path,
    )

    repo_source = repo_config_path if repo_config_path and repo_config_path.exists() else None
    repo_raw = (
        yaml.safe_load(repo_source.read_text(encoding="utf-8")) if repo_source is not None else {}
    )
    repo_data = repo_raw if isinstance(repo_raw, dict) else {}

    layer_sources: tuple[str, ...] = tuple(
        str(p) for p in (global_config_path if global_exists else None, repo_source) if p
    )

    for host_wide in sorted(host_wide_sections()):
        if host_wide in repo_data:
            raise host_wide_error(
                host_wide, fleet_dir=global_config_path.parent, repo_path=repo_config_path
            )

    merged_data: dict[str, Any] = {}
    all_sections = set(global_data.keys()) | set(repo_data.keys())
    known_sections = known_config_sections()

    for section in all_sections:
        global_section = global_data.get(section, {})
        repo_section = repo_data.get(section, {})

        global_section = global_section if isinstance(global_section, dict) else {}
        repo_section = repo_section if isinstance(repo_section, dict) else {}

        if section == "fleet" and "retired" in global_section:
            global_section = {
                key: value for key, value in global_section.items() if key != "retired"
            }
            logger.warning(
                "Layered config: ignoring user-global fleet.retired in %s -- "
                "retirement is per-repo (issue #2754)",
                global_config_path,
            )

        if section == "api_worker":
            merged_section = _deep_merge(global_section, repo_section)
        else:
            merged_section = {**global_section, **repo_section}
        if merged_section or section not in known_sections:
            merged_data[section] = merged_section

    if not merged_data:
        return replace(load_config(repo_config_path), sources=layer_sources)

    try:
        merged = replace(build_config_from_data(merged_data), sources=layer_sources)
        if repo_source is not None:
            try:
                emit_deprecated_key_reads(
                    repo_data,
                    source_path=repo_source,
                    state_path=repo_state_path(repo_root, merged.runtime.state_dir),
                )
            except Exception:  # noqa: BLE001 — deprecation telemetry must never break config load
                logger.debug("config_key_deprecated_read emit failed for %s", repo_source)
        return merged
    except ConfigError as exc:
        if not global_exists or not repo_data:
            raise
        if isinstance(exc, ConstructionError):
            raise
        repo_only = replace(load_config(repo_config_path), sources=(str(repo_config_path),))
        logger.warning(
            "Layered config: merged load failed validation; the global "
            "layer was discarded and the per-repo config used alone. "
            "global path=%s: %s",
            global_config_path,
            exc,
        )
        return repo_only


def load_fleet_global_config(
    load: Callable[..., OrchestratorConfig],
    cwd: Path,
    *,
    fleet_dir_override: str | None,
    fallback: _T,
    report: Callable[[Exception], None],
) -> OrchestratorConfig | _T:
    try:
        return load(cwd, None, fleet_dir_override=fleet_dir_override, require_global=True)
    except ConstructionError:
        raise
    except (ConfigError, RepoNotFoundError) as exc:
        report(exc)
        try:
            return load(cwd, None, fleet_dir_override=fleet_dir_override)
        except ConstructionError:
            raise
        except (ConfigError, RepoNotFoundError):
            return fallback
