from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .atomic_write import write_text_atomic

log = logging.getLogger(__name__)

_REVIEW_BASH_METACHARS = (
    "'",
    '"',
    "`",
    "$",
    "(",
    ")",
    "{",
    "}",
    "[",
    "]",
    "<",
    ">",
    "|",
    "&",
    ";",
    "!",
)

_REVIEW_BASH_NON_ASCII_WS = (
    "\t",
    "\n",
    "\r",
    "\v",
    "\f",
    "\x85",
    "\xa0",
    "\u1680",
    "\u2028",
    "\u2029",
    "\u202f",
    "\u205f",
    "\u3000",
    "\ufeff",
    *[chr(0x2000 + i) for i in range(11)],
)

_AUTH_CONTENT_ENV = "OPENCODE_AUTH_CONTENT"

_REVIEWER_PERMISSION: dict[str, Any] = {
    "*": "deny",
    "read": "allow",
    "glob": "allow",
    "grep": "allow",
    "list": "allow",
    "todowrite": "allow",
    "external_directory": "allow",
    "edit": "deny",
    "write": "deny",
    "bash": {
        "*": "deny",
        "git status": "allow",
        "git status *": "allow",
        "git diff": "allow",
        "git diff *": "allow",
        "git log": "allow",
        "git log *": "allow",
        "git show": "allow",
        "git show *": "allow",
        "git blame *": "allow",
        "git grep *": "allow",
        "git ls-files *": "allow",
        "git rev-parse *": "allow",
        "git branch --show-current": "allow",
        "git branch --list": "allow",
        "git branch --list *": "allow",
        "git remote -v": "allow",
        "git remote show *": "allow",
        "git describe *": "allow",
        "gh pr view": "allow",
        "gh pr view *": "allow",
        "gh pr diff *": "allow",
        "gh pr checks": "allow",
        "gh pr checks *": "allow",
        "gh issue view": "allow",
        "gh issue view *": "allow",
        "gh repo view *": "allow",
        "gh run list": "allow",
        "gh run list *": "allow",
        "gh run view *": "allow",
        "gh search *": "allow",
        **{f"*{ch}*": "deny" for ch in _REVIEW_BASH_METACHARS},
        **{f"*{ch}*": "deny" for ch in _REVIEW_BASH_NON_ASCII_WS},
        "* */-*": "deny",
        "*-/-*": "deny",
        "git grep -*": "deny",
        "git grep * -*": "deny",
        "git branch --list -*": "deny",
        "git branch --list * -*": "deny",
        "*--out*": "deny",
        "*git *--ex*": "deny",
        "*--open*": "deny",
        "*--textconv*": "deny",
        "*--web*": "deny",
        "*--o*u*t*p*u*t*": "deny",
        "*--?o*u*t*p*u*t*": "deny",
        "*git *--e*x*": "deny",
        "*git *--?e*x*": "deny",
        "*--t*e*x*t*c*o*n*v*": "deny",
        "*--?t*e*x*t*c*o*n*v*": "deny",
        "*--w*e*b*": "deny",
        "*--?w*e*b*": "deny",
        "* -o*": "deny",
    },
}


def _v2_permission_rules(permission: dict[str, Any]) -> list[dict[str, str]]:
    rules: list[dict[str, str]] = []
    for action, value in permission.items():
        tool = "shell" if action == "bash" else action
        if isinstance(value, str):
            rules.append({"action": tool, "resource": "*", "effect": value})
        else:
            for pattern, effect in value.items():
                if pattern == "*" and effect == "deny":
                    continue
                rules.append({"action": tool, "resource": pattern, "effect": effect})
    return rules


_REVIEWER_CONFIG: dict[str, Any] = {
    "$schema": "https://opencode.ai/config.json",
    "permission": _REVIEWER_PERMISSION,
    "permissions": _v2_permission_rules(_REVIEWER_PERMISSION),
    "autoupdate": False,
    "share": "disabled",
    "snapshot": False,
}


_REVIEW_ENV_STRIP = frozenset(
    {
        "GIT_EDITOR",
        "GIT_PAGER",
        "GIT_EXTERNAL_DIFF",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_PROXY_COMMAND",
        "PAGER",
        "EDITOR",
        "VISUAL",
        "GH_PAGER",
        "GH_FORCE_TTY",
        "GH_BROWSER",
        "BROWSER",
        "GH_EDITOR",
        "GH_HOST",
        "GH_HOSTS_FILE",
        "LESSOPEN",
        "LESSCLOSE",
        "LESSSECURE",
        "LESSEDIT",
        "OPENCODE_GIT_BASH_PATH",
        "COMSPEC",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_NAMESPACE",
        "GIT_EXEC_PATH",
        "SHELL",
        "BASH_ENV",
        "ENV",
        "ZDOTDIR",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONINSPECT",
        "PYTHONBREAKPOINT",
        "PYTHONEXECUTABLE",
        "PYTHONUSERBASE",
        "LD_PRELOAD",
        "LD_AUDIT",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "DYLD_FALLBACK_LIBRARY_PATH",
        "NODE_OPTIONS",
        "NODE_PATH",
        "UV_INDEX_URL",
        "UV_EXTRA_INDEX_URL",
        "UV_DEFAULT_INDEX",
        "UV_INDEX",
        "UV_FIND_LINKS",
        "UV_PYTHON",
        "UV_PYTHON_INSTALL_MIRROR",
        "UV_ENV_FILE",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PROJECT",
        "UV_CONFIG_FILE",
        "GH_CONFIG_DIR",
        "TMP",
        "TEMP",
        "TMPDIR",
        "GIT_CEILING_DIRECTORIES",
        "XDG_RUNTIME_DIR",
        "SSH_AUTH_SOCK",
    }
)

_REVIEW_ENV_STRIP_PREFIXES = (
    "GIT_CONFIG_KEY_",
    "GIT_CONFIG_VALUE_",
    "GIT_TRACE",
)


_REVIEW_OPENCODE_STRIPS = frozenset(
    {
        "OPENCODE_MODELS_URL",
        "OPENCODE_MODELS_PATH",
        "OPENCODE_LOG_LEVEL",
        "OPENCODE_PRINT_LOGS",
        "OPENCODE_SIMULATE",
        "OPENCODE_API_KEY",
        "OPENCODE_PASSWORD",
        "OPENCODE_SERVER_PASSWORD",
    }
)


def apply_review_env_pins(
    env: dict[str, str],
    *,
    base_pins: Mapping[str, str],
    data_dir: Path,
    scoped_auth: str | None,
) -> None:
    xdg_config = data_dir / "xdg" / "config"
    empty_home = data_dir / "empty-home"
    empty_managed = data_dir / "empty-managed-config"
    bash_startup = data_dir / "bash-startup.sh"
    startup_text = "GLOBIGNORE='-*:.*'\n"
    review_config_dir = xdg_config / "opencode"
    try:
        for directory in (data_dir, xdg_config, review_config_dir, empty_home, empty_managed):
            directory.mkdir(parents=True, exist_ok=True)
        write_text_atomic(bash_startup, startup_text, encoding="ascii")
    except OSError as exc:
        log.warning(
            "opencode review env: could not write %s (%s: %s) -- the "
            "GLOBIGNORE glob-char closure is not in place for this review",
            bash_startup,
            type(exc).__name__,
            exc,
        )
    review_pins: dict[str, str] = {
        **base_pins,
        "OPENCODE_CONFIG_CONTENT": json.dumps(_REVIEWER_CONFIG, separators=(",", ":")),
        "OPENCODE_PERMISSION": json.dumps(_REVIEWER_CONFIG["permission"], separators=(",", ":")),
        "OPENCODE_CONFIG_PROJECT_DISABLE": "1",
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_PURE": "1",
        "OPENCODE_DISABLE_EXTERNAL_SKILLS": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE_SKILLS": "1",
        "OPENCODE_CLI_CONFIG_CONTENT": "{}",
        "OPENCODE_CONFIG": "",
        "OPENCODE_CONFIG_DIR": str(review_config_dir),
        "OPENCODE_TEST_MANAGED_CONFIG_DIR": str(empty_managed),
        "OPENCODE_TEST_HOME": str(empty_home),
        "OPENCODE_DB": str(data_dir / "opencode.db"),
        "XDG_DATA_HOME": str(data_dir),
        "XDG_CONFIG_HOME": str(xdg_config),
        "XDG_STATE_HOME": str(data_dir / "xdg" / "state"),
        "XDG_CACHE_HOME": str(data_dir / "xdg" / "cache"),
        _AUTH_CONTENT_ENV: scoped_auth or "{}",
        "GIT_CONFIG_GLOBAL": str(empty_home / "gitconfig"),
        "GIT_CONFIG_SYSTEM": str(empty_home / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_PARAMETERS": "",
        "GIT_CONFIG_COUNT": "0",
        "PYTEST_ADDOPTS": "",
        "PYTEST_PLUGINS": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "BASH_ENV": str(bash_startup),
        "ENV": str(bash_startup),
    }
    pinned_names = {name.upper() for name in review_pins}
    for key in list(env):
        upper = key.upper()
        if (
            upper in pinned_names
            or upper in _REVIEW_ENV_STRIP
            or upper in _REVIEW_OPENCODE_STRIPS
            or upper.startswith(_REVIEW_ENV_STRIP_PREFIXES)
        ):
            del env[key]
    env.update(review_pins)
