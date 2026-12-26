from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from .issue_linking import fleet_owns_pr
from .merge_path.issue_labels import open_issue_labels

if TYPE_CHECKING:
    from .config import OrchestratorConfig

NOT_FLEET_OWNED_REASON = "not_fleet_owned"


def pr_fleet_owned(
    gh: Any,
    config: OrchestratorConfig,
    pr: Mapping[str, Any],
    issue_number: int,
    state: Mapping[str, Any],
) -> bool:
    entry = (state.get("issues") or {}).get(str(issue_number))
    if fleet_owns_pr(pr, (), entry, config):
        return True
    return fleet_owns_pr(pr, open_issue_labels(gh, issue_number) or (), entry, config)
