from __future__ import annotations

import os
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from . import layout
from .ledger_context import ledger_env
from .test_slots import ROLE_GATE, arm_env
from .worktree import _unlink_reparse_point, is_junction

PYTEST_XDIST_AUTO_NUM_WORKERS_VAR = "PYTEST_XDIST_AUTO_NUM_WORKERS"
DEFAULT_PYTEST_XDIST_AUTO_NUM_WORKERS = "2"

UV_NO_SYNC_VAR = "UV_NO_SYNC"
_UV_NO_SYNC_DEFAULT = "1"

ENABLE_CLAUDEAI_MCP_SERVERS_VAR = "ENABLE_CLAUDEAI_MCP_SERVERS"

if TYPE_CHECKING:
    from .config import OrchestratorConfig
    from .test_slots import SlotPoolConfig


def provider_api_key_env_vars(config: "OrchestratorConfig | None") -> tuple[str, ...]:
    if config is None:
        return ()
    api_worker = getattr(config, "api_worker", None)
    if api_worker is None:
        return ()
    providers = getattr(api_worker, "providers", None) or {}
    return tuple(
        sorted(
            {
                provider.api_key_env
                for provider in providers.values()
                if provider is not None and getattr(provider, "api_key_env", "")
            }
        )
    )


STRIPPED_GH_TOKEN_VARS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)


def strip_provider_api_keys(
    env: dict[str, str],
    config: "OrchestratorConfig | None",
) -> dict[str, str]:
    key_vars = provider_api_key_env_vars(config)
    if key_vars and os.name == "nt":
        wanted = {name.upper() for name in key_vars}
        for env_key in [k for k in env if k.upper() in wanted]:
            del env[env_key]
    else:
        for env_key in key_vars:
            env.pop(env_key, None)
    return env


def build_local_gate_env(
    test_slots: "SlotPoolConfig",
    issue_number: int,
    config: "OrchestratorConfig | None",
) -> dict[str, str]:
    gate_env = {
        **os.environ,
        **arm_env(test_slots, role=ROLE_GATE),
        **ledger_env("gate", issue_number),
    }
    return strip_provider_api_keys(gate_env, config)


WORKER_ENV_DEFAULTS: dict[str, str] = {"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}


def _dedupe_env_case(child_env: dict[str, str]) -> dict[str, str]:
    upper_to_key: dict[str, str] = {}
    result: dict[str, str] = {}
    for key, value in child_env.items():
        upper = key.upper()
        previous = upper_to_key.get(upper)
        if previous is not None and previous != key:
            del result[previous]
        result[key] = value
        upper_to_key[upper] = key
    return result


def _collapses_env_case() -> bool:
    return os.name == "nt"


def build_worker_env(
    sanitized_env: Mapping[str, str], env: Mapping[str, object] | None
) -> dict[str, str]:
    child_env = {
        **sanitized_env,
        **WORKER_ENV_DEFAULTS,
        **{str(k): str(v) for k, v in (env or {}).items()},
    }
    if _collapses_env_case():
        return _dedupe_env_case(child_env)
    return child_env


def _is_owned_venv(path: Path) -> bool:
    return path.is_dir() and not is_junction(path)


def _is_git_worktree(path: Path) -> bool:
    git_meta = path / ".git"
    return git_meta.exists() and not git_meta.is_dir()


def sanitize_env(
    target_path: Path,
    *,
    tmp_dir: Path | None = None,
    config: "OrchestratorConfig | None" = None,
) -> dict[str, str]:
    env = dict(os.environ)
    target_venv = target_path / ".venv"

    env.pop("UV_PROJECT_ENVIRONMENT", None)
    env.pop("PWD", None)
    env.pop("OLDPWD", None)
    env.pop("ACP_BACKEND", None)

    _claude_code_cfg = getattr(config, "claude_code", None)
    isolate_mcp = True if _claude_code_cfg is None else _claude_code_cfg.isolate_mcp
    if isolate_mcp:
        env[ENABLE_CLAUDEAI_MCP_SERVERS_VAR] = "false"
    else:
        env.pop(ENABLE_CLAUDEAI_MCP_SERVERS_VAR, None)

    if is_junction(target_venv) and _is_git_worktree(target_path):
        try:
            _unlink_reparse_point(target_venv)
        except OSError:
            pass

    if _is_owned_venv(target_venv):
        env["VIRTUAL_ENV"] = str(target_venv)
        env.setdefault(UV_NO_SYNC_VAR, _UV_NO_SYNC_DEFAULT)
    else:
        env.pop("VIRTUAL_ENV", None)

    for token_var in STRIPPED_GH_TOKEN_VARS:
        env.pop(token_var, None)

    strip_provider_api_keys(env, config)

    gh_config_dir = layout.gh_config_dir(target_path)
    gh_config_dir.mkdir(parents=True, exist_ok=True)
    env["GH_CONFIG_DIR"] = str(gh_config_dir)

    resolved_tmp_dir = tmp_dir if tmp_dir is not None else layout.worker_tmp_dir(target_path)
    shutil.rmtree(resolved_tmp_dir, ignore_errors=True)
    resolved_tmp_dir.mkdir(parents=True, exist_ok=True)
    (resolved_tmp_dir / ".gitignore").write_text("*\n", encoding="utf-8")
    env["TMP"] = str(resolved_tmp_dir)
    env["TEMP"] = str(resolved_tmp_dir)
    env["TMPDIR"] = str(resolved_tmp_dir)

    tmp_parent = Path(os.path.realpath(str(resolved_tmp_dir))).parent
    ceiling_entries = [
        entry for entry in env.get("GIT_CEILING_DIRECTORIES", "").split(os.pathsep) if entry
    ]
    for candidate in (str(tmp_parent), str(resolved_tmp_dir.parent)):
        if candidate not in ceiling_entries:
            ceiling_entries.append(candidate)
    env["GIT_CEILING_DIRECTORIES"] = os.pathsep.join(ceiling_entries)

    env.setdefault(PYTEST_XDIST_AUTO_NUM_WORKERS_VAR, DEFAULT_PYTEST_XDIST_AUTO_NUM_WORKERS)

    return env


def resolve_pytest_cap(
    sanitized_env: dict[str, str], worker_env_override: dict[str, str] | None
) -> tuple[str, str]:
    override = (worker_env_override or {}).get(PYTEST_XDIST_AUTO_NUM_WORKERS_VAR)
    if override is not None:
        return str(override), "config"
    if PYTEST_XDIST_AUTO_NUM_WORKERS_VAR in os.environ:
        return sanitized_env[PYTEST_XDIST_AUTO_NUM_WORKERS_VAR], "env"
    return (
        sanitized_env.get(
            PYTEST_XDIST_AUTO_NUM_WORKERS_VAR, DEFAULT_PYTEST_XDIST_AUTO_NUM_WORKERS
        ),
        "default",
    )


def resolve_uv_no_sync(
    target_path: Path,
    sanitized_env: dict[str, str],
    worker_env_override: dict[str, str] | None,
) -> tuple[str | None, str]:
    override = (worker_env_override or {}).get(UV_NO_SYNC_VAR)
    if override is not None:
        return str(override), "config"
    if UV_NO_SYNC_VAR in os.environ:
        return sanitized_env[UV_NO_SYNC_VAR], "env"
    if not _is_owned_venv(target_path / ".venv"):
        return None, "no-venv"
    return sanitized_env.get(UV_NO_SYNC_VAR, _UV_NO_SYNC_DEFAULT), "default"


__all__ = [
    "sanitize_env",
    "provider_api_key_env_vars",
    "strip_provider_api_keys",
    "resolve_pytest_cap",
    "resolve_uv_no_sync",
    "PYTEST_XDIST_AUTO_NUM_WORKERS_VAR",
    "DEFAULT_PYTEST_XDIST_AUTO_NUM_WORKERS",
    "UV_NO_SYNC_VAR",
    "ENABLE_CLAUDEAI_MCP_SERVERS_VAR",
    "STRIPPED_GH_TOKEN_VARS",
]
