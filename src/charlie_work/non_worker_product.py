from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import PurePosixPath

from .config import LAUNCHER_OWNED_DIRS
from .harnesses import HARNESS_REGISTRY

_LAUNCHER_OWNED_PR_BODY_RE = re.compile(
    r"^(?:PR_BODY.*|\.worker-pr-body|_pr_body|\.pr_body.*)\.md$", re.IGNORECASE
)


def _launcher_owned_file_matcher() -> Callable[[str], bool]:
    def _is_launcher_owned_file(raw_path: str) -> bool:
        path = PurePosixPath(str(raw_path).replace("\\", "/"))
        return len(path.parts) == 1 and _LAUNCHER_OWNED_PR_BODY_RE.match(path.name) is not None

    return _is_launcher_owned_file


def _launcher_owned_matcher() -> Callable[[str], bool]:
    excluded_dirs = [PurePosixPath(d) for d in LAUNCHER_OWNED_DIRS]
    is_launcher_owned_file = _launcher_owned_file_matcher()

    def _is_launcher_owned(raw_path: str) -> bool:
        path = PurePosixPath(str(raw_path).replace("\\", "/"))
        if any(path == d or d in path.parents for d in excluded_dirs):
            return True
        return is_launcher_owned_file(raw_path)

    return _is_launcher_owned


def _declared_scaffolding_matcher(
    injected_paths: tuple[str, ...] = (),
    materialize_dirs: tuple[str, ...] = (),
) -> Callable[[str], bool]:
    excluded = [
        PurePosixPath(str(p).replace("\\", "/")) for p in (*injected_paths, *materialize_dirs)
    ]

    def _is_declared(raw_path: str) -> bool:
        path = PurePosixPath(str(raw_path).replace("\\", "/"))
        return any(
            path == excluded_path or excluded_path in path.parents for excluded_path in excluded
        )

    return _is_declared


_ADAPTER_SHIM_ROOTS: frozenset[str] = frozenset(
    (
        *LAUNCHER_OWNED_DIRS,
        *(
            PurePosixPath(skill_dir).parts[0]
            for cap in HARNESS_REGISTRY.values()
            for skill_dir in cap.skill_dirs
        ),
    )
)
UNCOMMITTED_WORK_REASON_PREFIX = "worktree has uncommitted source work"
_UNCOMMITTED_REASON_PATH_LIMIT = 5


def _is_adapter_shim_path(raw_path: str) -> bool:
    parts = PurePosixPath(str(raw_path).replace("\\", "/")).parts
    return bool(parts) and parts[0] in _ADAPTER_SHIM_ROOTS


_WINDOWS_RESERVED_DEVICE_NAMES: frozenset[str] = frozenset(
    {
        "aux",
        "con",
        "nul",
        "prn",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


def _is_windows_reserved_name_path(raw_path: str) -> bool:
    name = PurePosixPath(str(raw_path).replace("\\", "/")).name
    stem = name.split(".", 1)[0]
    return stem.lower() in _WINDOWS_RESERVED_DEVICE_NAMES


def _dirty_reason_for_paths(dirty_paths: list[str]) -> str:
    source_paths = [p for p in dirty_paths if not _is_adapter_shim_path(p)]
    if not source_paths:
        return "worktree has uncommitted modifications"
    shown = ", ".join(source_paths[:_UNCOMMITTED_REASON_PATH_LIMIT])
    extra = len(source_paths) - _UNCOMMITTED_REASON_PATH_LIMIT
    suffix = f", +{extra} more" if extra > 0 else ""
    return f"{UNCOMMITTED_WORK_REASON_PREFIX} ({len(source_paths)} path(s): {shown}{suffix})"


def _non_worker_product_matcher(
    injected_paths: tuple[str, ...] = (),
    materialize_dirs: tuple[str, ...] = (),
    *,
    include_launcher_dirs: bool,
) -> Callable[[str], bool]:
    is_declared = _declared_scaffolding_matcher(injected_paths, materialize_dirs)
    is_launcher_owned = (
        _launcher_owned_matcher() if include_launcher_dirs else _launcher_owned_file_matcher()
    )

    def _is_non_worker_product(raw_path: str) -> bool:
        if os.name == "nt" and _is_windows_reserved_name_path(raw_path):
            return True
        return is_declared(raw_path) or is_launcher_owned(raw_path)

    return _is_non_worker_product
