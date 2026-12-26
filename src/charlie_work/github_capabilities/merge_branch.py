from __future__ import annotations

import json
from typing import Any, Protocol, runtime_checkable

from ci_fleet.github import GitHubError

from ..config_validation import ConfigError
from ..github_transport.request import GraphQLRequest, RestRequest
from ._base import CapabilityCollaborator, GitHubRunResult
from ._pr_mutations import enable_auto_merge
from ._send import send_graphql, send_result, send_text

_STRATEGY_FLAGS = {"merge": "--merge", "squash": "--squash", "rebase": "--rebase"}
_ADMIN_FLAG = "--admin"
_AUTO_FLAG = "--auto"
_MATCH_HEAD_FLAG = "--match-head-commit"

_MERGE_STATE_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) {"
    " pullRequest(number: $number) { mergeStateStatus } } }"
)
_REFUSAL_REASONS = {
    "BLOCKED": "the base branch policy prohibits the merge",
    "BEHIND": "the head branch is not up to date with the base branch",
    "DIRTY": "the merge commit cannot be cleanly created",
}
_ADMIN_WAIVES = frozenset({"BLOCKED", "BEHIND"})


def _dig(value: Any, *keys: str) -> Any:
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


@runtime_checkable
class MergeBranchLike(Protocol):
    def merge_pr(
        self, number: int, strategy: str, admin: bool = False, merge_flags: tuple[str, ...] = ()
    ) -> str: ...

    def delete_branch(self, branch: str) -> bool: ...

    def pr_update_branch(self, pr_number: int) -> bool: ...

    def pr_close(self, number: int) -> GitHubRunResult: ...

    def pr_reopen(self, number: int) -> GitHubRunResult: ...

    def push_empty_commit(self, branch: str) -> GitHubRunResult: ...

    def branch_protection(self, base: str) -> dict[str, Any] | None: ...


class MergeBranch(CapabilityCollaborator):
    def merge_pr(
        self, number: int, strategy: str, admin: bool = False, merge_flags: tuple[str, ...] = ()
    ) -> str:
        flags = tuple(merge_flags) if merge_flags else ((_ADMIN_FLAG,) if admin else ())
        sha: str | None = None
        auto = False
        for flag in flags:
            name, _, value = flag.partition("=")
            if name == _ADMIN_FLAG:
                continue
            if name == _AUTO_FLAG:
                auto = True
            elif name == _MATCH_HEAD_FLAG and value:
                sha = value
            else:
                raise ConfigError(
                    f"auto_merge.merge_flags: unsupported flag {flag!r}; supported: "
                    f"{_ADMIN_FLAG}, {_AUTO_FLAG}, {_MATCH_HEAD_FLAG}=<sha>"
                )
        if auto and sha is not None:
            raise ConfigError(
                f"auto_merge.merge_flags: {_AUTO_FLAG} cannot be combined with "
                f"{_MATCH_HEAD_FLAG}=<sha>"
            )
        if auto:
            enabled = enable_auto_merge(self, number, strategy)
            if not enabled.ok:
                raise GitHubError(
                    f"gh pr merge {number} --auto failed: {enabled.error or enabled.stderr}"
                )
            return f"merged #{number}"
        self._refuse_if_blocked(
            number, admin=any(f.partition("=")[0] == _ADMIN_FLAG for f in flags)
        )
        body: dict[str, str] = {"merge_method": strategy}
        if sha is not None:
            body["sha"] = sha
        text = send_text(
            self,
            RestRequest.of("PUT", f"repos/{{owner}}/{{repo}}/pulls/{number}/merge", body=body),
        )
        try:
            message = json.loads(text).get("message") if text else None
        except (ValueError, AttributeError):
            message = None
        return message if isinstance(message, str) and message else f"merged #{number}"

    def _refuse_if_blocked(self, number: int, *, admin: bool) -> None:
        owner, name = self._repo_owner_name()
        request = GraphQLRequest.of(
            _MERGE_STATE_QUERY, {"owner": owner, "name": name, "number": number}
        )
        body, error = send_graphql(self, request)
        node = _dig(body, "data", "repository", "pullRequest")
        if error is not None:
            raise GitHubError(f"gh pr merge {number} failed: {error}")
        state = node.get("mergeStateStatus") if isinstance(node, dict) else None
        if not isinstance(state, str) or not state:
            raise GitHubError(
                f"gh pr merge {number} failed: pull request #{number} returned no mergeStateStatus"
            )
        status = state.upper()
        reason = _REFUSAL_REASONS.get(status)
        if reason is None or (admin and status in _ADMIN_WAIVES):
            return
        hint = (
            ""
            if admin or status not in _ADMIN_WAIVES
            else " To use administrator privileges to immediately merge the pull request,"
            " add the `--admin` flag."
        )
        raise GitHubError(
            f"gh pr merge {number} failed: Pull request #{number} is not mergeable: {reason}.{hint}"
        )

    def delete_branch(self, branch: str) -> bool:
        try:
            send_text(
                self,
                RestRequest.of("DELETE", f"repos/{{owner}}/{{repo}}/git/refs/heads/{branch}"),
            )
        except GitHubError:
            return False
        return True

    def pr_update_branch(self, pr_number: int) -> bool:
        try:
            send_text(
                self,
                RestRequest.of("PUT", f"repos/{{owner}}/{{repo}}/pulls/{pr_number}/update-branch"),
            )
            return True
        except GitHubError:
            return False

    def pr_close(self, number: int) -> GitHubRunResult:
        return send_result(
            self,
            RestRequest.of(
                "PATCH",
                f"repos/{{owner}}/{{repo}}/pulls/{number}",
                body={"state": "closed"},
            ),
        )

    def pr_reopen(self, number: int) -> GitHubRunResult:
        return send_result(
            self,
            RestRequest.of(
                "PATCH",
                f"repos/{{owner}}/{{repo}}/pulls/{number}",
                body={"state": "open"},
            ),
        )

    def push_empty_commit(self, branch: str) -> GitHubRunResult:
        if self.dry_run:
            return GitHubRunResult(
                ok=True, returncode=0, stdout="", stderr="", value=None, error=None
            )

        ref_result = send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/git/refs/heads/{branch}"),
            json_output=True,
        )
        if not isinstance(ref_result, GitHubRunResult) or not ref_result.ok:
            error = (
                ref_result.error
                if isinstance(ref_result, GitHubRunResult)
                else f"unexpected response reading ref for branch {branch!r}"
            )
            return GitHubRunResult(
                ok=False,
                returncode=ref_result.returncode if isinstance(ref_result, GitHubRunResult) else 0,
                stdout="",
                stderr="",
                value=None,
                error=error or f"failed to read ref for branch {branch!r}",
            )
        ref_value = ref_result.value
        tip_sha = ref_value.get("object", {}).get("sha") if isinstance(ref_value, dict) else None
        if not isinstance(tip_sha, str) or not tip_sha:
            return GitHubRunResult(
                ok=False,
                returncode=0,
                stdout="",
                stderr="",
                value=None,
                error=f"could not determine tip SHA for branch {branch!r}",
            )

        commit_lookup = send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/git/commits/{tip_sha}"),
            json_output=True,
        )
        if not isinstance(commit_lookup, GitHubRunResult) or not commit_lookup.ok:
            error = (
                commit_lookup.error
                if isinstance(commit_lookup, GitHubRunResult)
                else f"unexpected response reading commit {tip_sha!r}"
            )
            return GitHubRunResult(
                ok=False,
                returncode=(
                    commit_lookup.returncode if isinstance(commit_lookup, GitHubRunResult) else 0
                ),
                stdout="",
                stderr="",
                value=None,
                error=error or f"failed to read commit {tip_sha!r}",
            )
        commit_value = commit_lookup.value
        tree_sha = (
            commit_value.get("tree", {}).get("sha") if isinstance(commit_value, dict) else None
        )
        if not isinstance(tree_sha, str) or not tree_sha:
            return GitHubRunResult(
                ok=False,
                returncode=0,
                stdout="",
                stderr="",
                value=None,
                error=f"could not determine tree SHA for commit {tip_sha!r}",
            )

        new_commit = send_result(
            self,
            RestRequest.of(
                "POST",
                "repos/{owner}/{repo}/git/commits",
                body={
                    "message": "chore: retrigger CI (empty commit)",
                    "tree": tree_sha,
                    "parents": [tip_sha],
                },
            ),
            json_output=True,
        )
        if not isinstance(new_commit, GitHubRunResult) or not new_commit.ok:
            error = (
                new_commit.error
                if isinstance(new_commit, GitHubRunResult)
                else "unexpected response creating empty commit"
            )
            return GitHubRunResult(
                ok=False,
                returncode=new_commit.returncode if isinstance(new_commit, GitHubRunResult) else 0,
                stdout="",
                stderr="",
                value=None,
                error=error or "failed to create empty commit",
            )
        new_commit_value = new_commit.value
        new_sha = new_commit_value.get("sha") if isinstance(new_commit_value, dict) else None
        if not isinstance(new_sha, str) or not new_sha:
            return GitHubRunResult(
                ok=False,
                returncode=0,
                stdout="",
                stderr="",
                value=None,
                error="empty-commit creation response had no sha",
            )

        ref_update = send_result(
            self,
            RestRequest.of(
                "PATCH",
                f"repos/{{owner}}/{{repo}}/git/refs/heads/{branch}",
                body={"sha": new_sha},
            ),
            json_output=True,
        )
        if not isinstance(ref_update, GitHubRunResult):
            return GitHubRunResult(
                ok=False,
                returncode=0,
                stdout="",
                stderr="",
                value=None,
                error=f"unexpected response updating ref for branch {branch!r}",
            )
        return ref_update

    def branch_protection(self, base: str) -> dict[str, Any] | None:
        cache_key = ("branch_protection", base)
        if cache_key in self._list_cache:
            return self._list_cache[cache_key]
        result = send_result(
            self,
            RestRequest.of("GET", f"repos/{{owner}}/{{repo}}/branches/{base}/protection"),
            json_output=True,
        )
        value: dict[str, Any] | None = None
        if isinstance(result, GitHubRunResult):
            value = result.value if result.ok and isinstance(result.value, dict) else None
        elif isinstance(result, dict):
            value = result
        self._list_cache[cache_key] = value
        return value
