from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from charlie_work.github import GitHub


@dataclass(frozen=True)
class GitHubRunResult:
    ok: bool
    returncode: int
    stdout: str
    stderr: str
    value: Any | None = None
    error: str | None = None


_LIST_LIMIT = 500


RUN_LIST_FIELDS = "databaseId,status,createdAt,headBranch"


class CapabilityCollaborator:
    def __init__(self, owner: GitHub) -> None:
        self._owner = owner

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        if name == "_owner":
            raise AttributeError(name)
        owner = self.__dict__.get("_owner")
        if owner is None:
            raise AttributeError(
                f"{type(self).__name__!r} object has no attribute {name!r} "
                "(and no owner to forward to)"
            )
        return getattr(owner, name)
