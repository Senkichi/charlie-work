"""Whether the repo a cloud session works on is public, as ``gh`` reports it.

Shared by the watcher, which refuses to publish a worker prompt on a public repo,
by the launcher, which reads the visibility for a watcher whose environment has no
``gh`` login, and by the doctor, which reports the same condition ahead of time.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from ..selection_wrapper import repo_slug
from ..subprocess_runner import run_captured

VISIBILITY_TIMEOUT_SECONDS = 30
PUBLIC = "PUBLIC"
# The values GitHub reports; the watcher accepts no other as ``--repo-visibility``.
VISIBILITIES = (PUBLIC, "PRIVATE", "INTERNAL")


def repo_visibility(repo: Path, *, env: Mapping[str, str] | None = None) -> str | None:
    """The visibility of ``repo``'s ``origin`` (``PUBLIC``, ``PRIVATE`` or ``INTERNAL``).

    ``None`` when ``origin`` is not a GitHub repo, or ``gh`` cannot run, times
    out or answers something that is not a visibility string. ``env``, when
    given, is the complete environment ``gh`` runs in.
    """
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
