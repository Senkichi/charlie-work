from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from ci_fleet.github import GitHubError

from ..github_transport.request import ACCEPT_DIFF, RestRequest
from ._base import CapabilityCollaborator, GitHubRunResult
from ._send import send_json, send_result


@runtime_checkable
class RepoMetaLike(Protocol):
    def name_with_owner(self) -> str: ...

    def compare(self, base: str, head: str) -> dict[str, Any] | None: ...

    def compare_diff(self, base: str, head: str) -> str | None: ...

    def commit(self, sha: str) -> GitHubRunResult: ...

    def invalidate_list_cache(self) -> None: ...


class RepoMeta(CapabilityCollaborator):
    def invalidate_list_cache(self) -> None:
        self._list_cache.clear()

    def commit(self, sha: str) -> GitHubRunResult:
        return send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/commits/{sha}"),
            json_output=True,
        )

    def compare(self, base: str, head: str) -> dict[str, Any] | None:
        result = send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/compare/{base}...{head}"),
            json_output=True,
        )
        return result.value if result.ok and isinstance(result.value, dict) else None

    def compare_diff(self, base: str, head: str) -> str | None:
        result = send_result(
            self,
            RestRequest.of(
                "GET", f"repos/{{owner}}/{{repo}}/compare/{base}...{head}", accept=ACCEPT_DIFF
            ),
        )
        return result.value if result.ok and isinstance(result.value, str) else None

    def name_with_owner(self) -> str:
        cache_key = ("name_with_owner",)
        cached = self._list_cache.get(cache_key)
        if isinstance(cached, str):
            return cached

        result = send_json(self, RestRequest.of("GET", "repos/{owner}/{repo}"))
        if not isinstance(result, dict):
            raise GitHubError("Expected dict from GET repos/{owner}/{repo}")
        name_with_owner = result.get("full_name")
        if not isinstance(name_with_owner, str):
            raise GitHubError("Expected full_name string in GET repos/{owner}/{repo} output")
        self._list_cache[cache_key] = name_with_owner
        return name_with_owner
