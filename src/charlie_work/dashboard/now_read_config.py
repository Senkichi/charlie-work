from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from .. import global_config
from ..config_validation import ConfigError


@dataclass(frozen=True)
class RepoConfigRead:
    worker_cap: int
    review_cap: int
    reviews_dir: str
    global_worker_cap: int
    global_review_cap: int
    managed_root: str


def read_repo_config(repo_root: Path, fleet_dir_override: str | None) -> RepoConfigRead | None:
    try:
        cfg = global_config.load_layered_config(repo_root, fleet_dir_override=fleet_dir_override)
    except (ConfigError, OSError, ValueError, yaml.YAMLError):
        return None
    return RepoConfigRead(
        worker_cap=cfg.dispatch.max_concurrent_sessions,
        review_cap=cfg.review_dispatch.max_concurrent_reviews,
        reviews_dir=cfg.review_dispatch.reviews_dir,
        global_worker_cap=cfg.fleet.global_max_concurrent_sessions,
        global_review_cap=cfg.fleet.global_max_concurrent_reviews,
        managed_root=cfg.runner_allocation.managed_root or cfg.runner_scaling.managed_root,
    )
