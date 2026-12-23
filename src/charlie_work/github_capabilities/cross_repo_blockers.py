from __future__ import annotations

from typing import Any


class CrossRepoBlocker(int):
    repo: str

    def __new__(cls, number: int, repo: str) -> CrossRepoBlocker:
        obj = super().__new__(cls, number)
        obj.repo = repo.lower()
        return obj

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CrossRepoBlocker):
            return int(self) == int(other) and self.repo == other.repo
        return False

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return hash((self.repo, int(self)))

    def __repr__(self) -> str:
        return f"CrossRepoBlocker({self.repo}#{int(self)})"


def repo_from_repository_url(url: Any) -> str | None:
    if not isinstance(url, str) or "/repos/" not in url:
        return None
    slug = url.rsplit("/repos/", 1)[1].strip("/")
    return slug if slug.count("/") == 1 else None


def make_blocker(number: int, repo: str | None, current_repo: str | None) -> int:
    if not repo:
        return number
    if current_repo is not None and repo.lower() == current_repo.lower():
        return number
    return CrossRepoBlocker(number, repo)


def blocker_ref(blocker: int) -> int | str:
    if isinstance(blocker, CrossRepoBlocker):
        return f"{blocker.repo}#{int(blocker)}"
    return int(blocker)


def blocker_refs(blockers: list[int]) -> list[int | str]:
    return [blocker_ref(b) for b in blockers]
