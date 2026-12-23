from __future__ import annotations

from typing import Any

from .config import OrchestratorConfig


def is_queue_bot_pr(pr: dict[str, Any], config: OrchestratorConfig) -> bool:
    queue_bot_login = config.auto_merge.queue_bot_login
    if not queue_bot_login:
        return False
    author = pr.get("author")
    if isinstance(author, dict):
        return author.get("login") == queue_bot_login
    return False
