from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from ..selection_wrapper import repo_slug
from ..subprocess_runner import run_captured

VISIBILITY_TIMEOUT_SECONDS = 30
PUBLIC = "PUBLIC"
VISIBILITIES = (PUBLIC, "PRIVATE", "INTERNAL")


def repo_visibility(repo: Path, *, env: Mapping[str, str] | None = None) -> str | None:
    slug = repo_slug(repo)
    if slug is None or slug.startswith("local/"):
        return None
    result = run_captured(
        ["gh", "repo", "view", slug, "--json", "visibility"],
        cwd=repo,
        timeout_seconds=VISIBILITY_TIMEOUT_SECONDS,
        base_env=env,
    )
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        return None
    visibility = payload.get("visibility") if isinstance(payload, dict) else None
    return (
        visibility.strip().upper() if isinstance(visibility, str) and visibility.strip() else None
    )
