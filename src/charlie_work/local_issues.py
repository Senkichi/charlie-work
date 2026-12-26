"""Local-file issue backend: a ``GitHubLike`` for repos with no GitHub remote.

``OrchestratorApp`` never constructs its GitHub client -- it is handed one
(``gh: GitHubLike``). That injection point is the whole integration: the
dispatch path reaches ~10 distinct ``gh`` members (``issue_list``, ``pr_list``,
``merged_pr_list``, ``are_issues_open``, ``labels.transition(gh, ...)``, ...),
so a ``if config.local_issues.enabled`` branch at the ``issue_list`` call site
would need a sibling branch at every one of the others. Substituting the
injected object needs none, and ``labels.transition`` -- the single owner of
every label edge -- works unmodified because it only ever calls
``add_issue_label`` / ``remove_issue_label``.

The surface splits in two:

- **Issues and labels are real**, backed by ``local_issue_files``.
- **Everything PR/CI/merge-shaped is a null object.** A repo with no remote has
  no pull requests, so *reads* answer in each member's existing "nothing
  there" vocabulary (``[]`` / ``{}`` / ``None`` -- the same values the real
  client returns for an empty repo) and the PR-driven lanes (review dispatch,
  merge train, finalization) find nothing to do. *Writes* to that surface fail
  as values or raise ``GitHubError``, exactly as the real client does when
  ``gh`` fails: nothing should reach them when ``pr_list()`` is empty, so
  reaching one is a bug worth hearing about, not a no-op worth hiding.

``github_client_for`` is the only place that chooses between the two backends.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar, Literal

from .config import DispatchConfig, OrchestratorConfig
from .github import GitHubError, GitHubLike, GitHubRunResult
from .github_capabilities.pull_requests import MergedPRSearchResult
from .local_no_remote import (
    NO_REMOTE as _NO_REMOTE,
    NoRemoteCiFleet,
    NoRemoteDiagnostics,
    NoRemoteListings,
    NoRemoteLookups,
    NoRemoteTimeline,
    NoRemoteWorkflowRuns,
    no_remote_result,
    refuse_no_remote,
)
from .outbound_body_guard import (
    OutboundBodyGuardError,
    check_outbound_write,
    refusal_summary,
)
from .local_issue_files import (
    IssueFileError,
    IssueFileProblem,
    IssueScan,
    LocalIssue,
    append_comment,
    issue_number_from_name,
    new_issue_filename,
    render_flow_list,
    render_issue_text,
    rewrite_body,
    rewrite_frontmatter_key,
    scan_issues,
    write_text_atomic,
)
from .local_issue_commits import queue_issue_write
from .local_lane import (
    branch_head_sha,
    is_ancestor,
    is_patch_equivalent,
    worker_branch_heads,
)
from .safe_path import require_contained

logger = logging.getLogger(__name__)

# Per-flush commit verbs (issue #2434): the frontmatter key a write touched
# maps to the ``<verb>`` in ``chore(issues): <verb> #<n>``. ``close_issue``
# touches ``state`` and ``resolved``; both map to "close" so the flush's
# verb-dedupe keeps one word for the intent.
_TRACKER_VERB_BY_KEY = {"state": "close", "labels": "label", "resolved": "close"}

# How ``local_work_park._post_branch_comment`` records the worker branch on
# the issue itself: "Work for this issue is committed on branch `<name>`."
_PARK_COMMENT_BRANCH_RE = re.compile(r"committed on branch `([^`]+)`")


def _closed_issue_work_unlanded(
    repo_root: Path, branch_prefix: str, issue: LocalIssue
) -> tuple[bool, list[str]]:
    """Whether a closed issue's worker branch is not contained in local HEAD.

    Returns ``(unlanded, patch_equivalent)``: ``unlanded`` is True when some
    candidate tip is neither an ancestor of ``HEAD`` nor patch-equivalent to
    it; ``patch_equivalent`` names the candidate branches whose tips failed
    the ancestry check but carry no ``+`` commit under ``git cherry`` --
    the rebase/cherry-pick landing shape, where the deliverable IS on
    ``HEAD`` but the tip is not an ancestor of it (issue #1967). Callers
    that treat ``patch_equivalent`` should only do so when ``unlanded`` is
    False: a second genuinely-unlanded branch means the fallback did not
    satisfy the blocker.

    On this backend nothing sits between "worker finished" and "issue
    closed": a human flips ``state: closed`` by hand, and can do it before
    (or without ever) merging the branch the work lives on. When such a
    branch exists and its tip is not an ancestor of ``HEAD``, the closed
    frontmatter is not proof the deliverable landed, so the issue still
    blocks its dependents (issue #1820).

    Candidate branch names come from the two channels the pipeline already
    writes: the park comment naming the branch on the issue
    (``local_work_park._post_branch_comment``) and the live
    ``refs/heads/{branch_prefix}-{n}[-*]`` namespace (which also covers an
    issue closed while a dispatched worker's branch was still in flight).
    A candidate whose ref no longer resolves is skipped rather than counted
    as unlanded: merged-then-deleted is the default lane's own end state
    (``auto_merge.delete_branch``), so demanding the ref would wedge every
    dependent behind a normal merge.

    Fails open on a non-git ``repo_root``: with no repository there is no
    branch evidence to weigh, and ``state: closed`` keeps its historical
    verdict. A ``git cherry`` failure also keeps the unlanded verdict --
    the fallback only ever *removes* a blocker on positive patch-id proof.
    """
    if not (repo_root / ".git").exists():
        return False, []
    heads = worker_branch_heads(repo_root, branch_prefix, issue.number)
    for comment in issue.comments:
        for match in _PARK_COMMENT_BRANCH_RE.finditer(comment):
            name = match.group(1).strip().removeprefix("refs/heads/")
            if name and name not in heads:
                tip = branch_head_sha(repo_root, name)
                if tip is not None:
                    heads[name] = tip
    unlanded = False
    patch_equivalent: list[str] = []
    for name, tip in heads.items():
        if is_ancestor(repo_root, tip, "HEAD"):
            continue
        if is_patch_equivalent(repo_root, tip):
            patch_equivalent.append(name)
        else:
            unlanded = True
    return unlanded, patch_equivalent


# ``check_graphql_rate_limit`` reports (sufficient, remaining, reset_at). There
# is no quota to exhaust; any positive ``remaining`` reads as "plenty".
_UNLIMITED_REMAINING = 5000


@dataclass(frozen=True)
class LocalFileGitHub(
    NoRemoteCiFleet,
    NoRemoteDiagnostics,
    NoRemoteListings,
    NoRemoteLookups,
    NoRemoteTimeline,
    NoRemoteWorkflowRuns,
):
    """``GitHubLike`` over a directory of markdown issue files."""

    # Capability flag, probed with ``getattr(gh, "publishes_pull_requests",
    # True)`` so the real client and every existing test double keep the
    # default. ``dead_worker_reap._attempt_salvage`` reads it to decide what
    # "publish the worker's commits" means: push + PR, or -- here -- leave the
    # branch where it is and hand the issue to a human as review-ready.
    publishes_pull_requests: ClassVar[bool] = False

    repo_root: Path
    issues_dir: Path
    dry_run: bool = False
    # ``runtime.state_dir`` carried through ``github_client_for`` so the
    # outbound-body secret guard (issue #1505) can locate ``events.db`` for
    # the refusal event -- the same resolution the real client's
    # ``RuntimeConfig`` provides. ``None`` falls back to the default state
    # dir; only test/direct constructions omit it.
    state_dir: str | None = None
    # ``dispatch.branch_prefix``, carried through ``github_client_for`` for
    # the same reason: ``are_issues_open`` needs the convention namespace
    # (``{prefix}-<n>-*``) to find a closed issue's worker branch. The default
    # mirrors ``DispatchConfig.branch_prefix``'s own default rather than
    # duplicating the literal; only direct constructions see it.
    branch_prefix: str = DispatchConfig.branch_prefix
    # Holds exactly one kind of entry: ``("issue_dependencies", n) -> []``,
    # the warm-cache contract ``Issues.issue_dependencies`` documents. The
    # per-issue ``get_github_issue_dependencies`` reads this key before it
    # falls back to ``gh api``; without the entry it would call ``run()``,
    # fail, and log a "dependencies API failed" warning per issue per pass
    # for a condition that is not a failure. The entry can never go stale --
    # a file-backed issue has no GitHub-native dependency edges, ever.
    #
    # Issue *content* is deliberately never cached: re-reading a few dozen
    # small files is cheaper than being wrong about a label this same process
    # changed a moment ago.
    _list_cache: dict[Any, Any] = field(default_factory=dict, compare=False, repr=False)
    # Problems already warned about by THIS instance. ``_scan`` runs many
    # times per pass (every ``issue_list`` / ``issue_view`` / ``_mutate``), and
    # the fleet loop rebuilds the app -- and so this client -- every pass, so
    # the set's lifetime is "one pass": one warning per broken file per pass,
    # not one per read.
    _reported: set[tuple[Path, str]] = field(default_factory=set, compare=False, repr=False)
    # Closed issue numbers already reported as still-blocking on unmerged
    # branch work -- one warning per issue per instance, matching
    # ``_reported``'s per-pass dedupe rationale.
    _unmerged_blocker_warned: set[int] = field(default_factory=set, compare=False, repr=False)
    # Issue #1967: closed issues whose blocker verdict the patch-equivalence
    # fallback satisfied -- issue number -> (satisfied branch names, base
    # ref). ``are_issues_open`` has no event channel, so the orchestrator
    # drains this map once per pass (``drain_patch_equiv_satisfied``) and
    # emits ``local_blocker_satisfied_by_patch_equivalence`` per issue.
    # ``_patch_equiv_noted`` bounds collection to once per issue per
    # instance, matching ``_unmerged_blocker_warned``'s dedupe rationale.
    _patch_equiv_satisfied: dict[int, tuple[tuple[str, ...], str]] = field(
        default_factory=dict, compare=False, repr=False
    )
    _patch_equiv_noted: set[int] = field(default_factory=set, compare=False, repr=False)

    def __post_init__(self) -> None:
        # Boundary check, once: ``issues_dir`` is config-derived, and every
        # write below targets a path beneath it.
        require_contained(self.repo_root, self.issues_dir, context="local_issues.issues_dir")

    # -- file access -------------------------------------------------------

    def _scan(self) -> IssueScan:
        scan = scan_issues(self.issues_dir)
        self._handle_scan_problems(scan.problems)
        for issue in scan.issues:
            self._list_cache.setdefault(("issue_dependencies", issue.number), [])
        return scan

    def _handle_scan_problems(self, problems: tuple[IssueFileProblem, ...]) -> None:
        """Decide what an unusable issue file costs the pass.

        Called on every scan with the files that were issue-shaped by name but
        could not be loaded (bad YAML, bad ``state``, duplicate number, missing
        directory). Those files are already excluded from the returned issues.

        Policy: a **missing directory** raises ``GitHubError`` -- there is no
        issue set to act on, the config points at nothing, and a pass that
        proceeds would conclude "zero issues" with a clean exit; deferring the
        pass is the same loud outcome a ``gh`` outage gets. Every **per-file**
        problem is a warning and the pass goes on: the broken file is already
        excluded, so one typo must not hold the other issues hostage, and a
        duplicate number is safe to skip precisely because the scan drops
        *both* claimants rather than guessing. Warnings are deduplicated per
        instance (see ``_reported``): the operator reads the log, and the same
        line forty times a pass is how a log stops being read. No event is
        emitted -- nothing would consume it, and the label state is untouched.
        """
        for problem in problems:
            if problem.path == self.issues_dir:
                raise GitHubError(f"local_issues.issues_dir: {problem.path}: {problem.reason}")
            key = (problem.path, problem.reason)
            if key in self._reported:
                continue
            self._reported.add(key)
            logger.warning("local issue file skipped: %s: %s", problem.path.name, problem.reason)

    def _issue_url(self, issue: LocalIssue) -> str:
        return f"local://{issue.path.relative_to(self.repo_root).as_posix()}"

    def _to_dict(self, issue: LocalIssue) -> dict[str, Any]:
        return issue.to_github_dict(url=self._issue_url(issue))

    def _mutate(self, number: int, key: str, update: Any) -> bool:
        """Rewrite one frontmatter key of issue ``number``. Never raises.

        ``update`` maps the freshly-read ``LocalIssue`` to the rendered value,
        or ``None`` for "already as desired" (idempotent success, no write --
        so an unchanged label set does not touch the file's mtime or dirty the
        consumer repo's working tree).
        """
        issue = self._scan().by_number().get(number)
        if issue is None:
            logger.warning("local issue #%d not found under %s", number, self.issues_dir)
            return False
        rendered = update(issue)
        if rendered is None or self.dry_run:
            return True
        try:
            text = issue.path.read_bytes().decode("utf-8")
            write_text_atomic(issue.path, rewrite_frontmatter_key(text, key, rendered))
        except (OSError, UnicodeDecodeError, IssueFileError) as exc:
            logger.warning("local issue #%d: could not update '%s': %s", number, key, exc)
            return False
        # Issue #2434: the write happened; queue it for the pass-end commit so
        # the consumer repo's tracked tracker files do not stay dirty.
        queue_issue_write(
            self.repo_root, self.issues_dir, issue.path, _TRACKER_VERB_BY_KEY.get(key, "update")
        )
        return True

    # -- IssuesLike --------------------------------------------------------

    def issue_list(self, labels: Any = None, state: Any = None) -> list[dict[str, Any]]:
        wanted = {labels} if isinstance(labels, str) else set(labels or ())
        effective_state = str(state or "open").lower()
        selected = [
            issue
            for issue in self._scan().issues
            if wanted <= set(issue.labels)  # gh's repeated --label is AND
            and (effective_state == "all" or issue.state.lower() == effective_state)
        ]
        # gh lists newest first.
        return [self._to_dict(i) for i in sorted(selected, key=lambda i: i.number, reverse=True)]

    def issue_view(self, number: int, *, fields: str | None = None) -> dict[str, Any]:
        issue = self._scan().by_number().get(number)
        return self._to_dict(issue) if issue is not None else {}

    def close_issue(self, number: int) -> bool:
        """Set ``state: closed`` (and stamp ``resolved`` if unset). Idempotent."""
        closed = self._mutate(number, "state", lambda i: "closed" if i.is_open else None)
        if closed and not self.dry_run:
            today = datetime.now(UTC).date().isoformat()
            self._mutate(number, "resolved", lambda i: None if i.resolved else f'"{today}"')
        return closed

    def are_issues_open(self, issue_numbers: list[int]) -> set[int]:
        """The subset of ``issue_numbers`` that still count as open.

        ``state: open`` frontmatter, plus -- issue #1820 -- a ``closed``
        issue whose worker branch tip is not reachable from local HEAD. This
        backend's whole dependency gate resolves blocker state through this
        one method, so it is the single place that can enforce "closed must
        mean merged": there is no remote or PR boundary where a premature
        close would otherwise be caught. A closed issue with no resolvable
        worker branch (never dispatched, or merged and the ref cleaned up)
        keeps the plain frontmatter verdict.

        Issue #1967: reachability alone under-reports landed work -- a
        branch whose commits were rebased or cherry-picked onto ``HEAD`` is
        never an ancestor of it. A non-ancestor tip therefore still counts
        as landed when ``git cherry`` finds no ``+`` commit on it (patch-id
        equivalence); the issues that fallback un-blocks are collected on
        ``_patch_equiv_satisfied`` for the orchestrator to drain into a
        ``local_blocker_satisfied_by_patch_equivalence`` event per issue.
        """
        by_number = self._scan().by_number()
        open_numbers = {n for n in issue_numbers if n in by_number and by_number[n].is_open}
        for n in issue_numbers:
            issue = by_number.get(n)
            if issue is None or issue.is_open:
                continue
            unlanded, patch_equivalent = _closed_issue_work_unlanded(
                self.repo_root, self.branch_prefix, issue
            )
            if unlanded:
                if n not in self._unmerged_blocker_warned:
                    self._unmerged_blocker_warned.add(n)
                    logger.warning(
                        "local issue #%d is closed but its worker branch is not "
                        "merged into HEAD; still counts as an open blocker",
                        n,
                    )
                open_numbers.add(n)
            elif patch_equivalent and n not in self._patch_equiv_noted:
                self._patch_equiv_noted.add(n)
                self._patch_equiv_satisfied[n] = (tuple(sorted(patch_equivalent)), "HEAD")
        return open_numbers

    def issue_dependencies(self, issue_numbers: list[int]) -> dict[int, list[int]]:
        # GitHub-native "blocked by" edges have no file equivalent. Blockers
        # declared in the issue *body* are still honoured: ``parse_blockers``
        # reads them and resolves state through ``are_issues_open`` above.
        for number in issue_numbers:
            self._list_cache.setdefault(("issue_dependencies", number), [])
        return {number: [] for number in issue_numbers}

    def _next_issue_number(self) -> int:
        """One past the largest issue-number prefix under ``issues_dir``.

        Numbers are claimed by *filename*, so every ``NNN_*.md`` name counts
        -- including files ``scan_issues`` dropped as unreadable or
        duplicated: reusing one of those numbers would mint a third claimant
        for a number the scan already refuses to serve.
        """
        used = [
            number
            for entry in self.issues_dir.iterdir()
            if (number := issue_number_from_name(entry.name)) is not None
        ]
        return max(used, default=0) + 1

    def create_issue(self, title: str, body: str, labels: Sequence[str] = ()) -> int | None:
        """Create a local issue file; the new issue number, or ``None``.

        The ``NNN_<slug>.md`` file is written atomically with the next free
        number and the caller's labels rendered into frontmatter, verbatim.
        ``None`` on a secret-guard refusal, on a write failure, on a body
        carrying reserved comment markup, or on text the file format cannot
        store (``render_issue_text`` raises ``IssueFileError`` -- it parses
        its own output back first, so a DEL/C1 or empty title is refused
        rather than stored unparseable; an unencodable title, body, or
        label fails ``write_text_atomic``'s encode as ``UnicodeEncodeError``,
        caught with the other ``ValueError`` write failures) -- or in
        dry-run, the same failure vocabulary the real client's
        ``create_issue`` uses. A missing ``issues_dir`` raises
        ``GitHubError`` exactly as every read does: that is a config error,
        not a write failure.
        """
        # Raises GitHubError on a missing issues_dir, like every read and
        # mutation: that is a config error, not a write failure -- even in
        # dry-run (_mutate and issue_comment scan before their dry_run check).
        self._scan()
        if self.dry_run:
            return None
        try:
            matches = check_outbound_write(
                surface="create_issue",
                parts=(("title", title), ("body", body)),
                repo_root=self.repo_root,
                state_dir=self.state_dir,
            )
        except OutboundBodyGuardError as exc:
            logger.warning("local issue create refused: %s", exc)
            return None
        if matches:
            logger.warning(
                "local issue create refused: %s", refusal_summary("create_issue", matches)
            )
            return None
        try:
            number = self._next_issue_number()
            path = self.issues_dir / new_issue_filename(number, title)
            created = datetime.now(UTC).date().isoformat()
            write_text_atomic(
                path,
                render_issue_text(title=title, body=body, labels=tuple(labels), created=created),
            )
        except (OSError, ValueError) as exc:
            # ValueError covers IssueFileError plus UnicodeEncodeError /
            # UnicodeDecodeError: text the format cannot store (an
            # unencodable lone surrogate, a title that cannot round-trip)
            # is a write failure, so it comes back as None like the rest.
            logger.warning("local issue create failed: %s", exc)
            return None
        queue_issue_write(self.repo_root, self.issues_dir, path, "create")
        return number

    def edit_issue_body(self, number: int, body: str) -> bool:
        """Rewrite only issue ``number``'s body. Returns False on failure.

        Frontmatter, the comments block, and the file's newline convention
        survive unchanged (``local_issue_files.rewrite_body`` -- which also
        normalizes the incoming body's line endings to the file's own, and
        re-emits it between the closing fence and the body when the fence
        sits at EOF). ``False`` on a missing issue, a secret-guard refusal,
        a write failure, or a body the file format cannot store -- reserved
        comment markup, or text ``write_text_atomic`` cannot encode
        (``UnicodeEncodeError``, a ``ValueError`` like ``IssueFileError``) --
        or in dry-run, matching the real client's ``edit_issue_body``.
        """
        issue = self._scan().by_number().get(number)
        if issue is None:
            logger.warning("local issue #%d not found under %s", number, self.issues_dir)
            return False
        if self.dry_run:
            return False
        try:
            matches = check_outbound_write(
                surface="edit_issue_body",
                parts=(("body", body),),
                repo_root=self.repo_root,
                state_dir=self.state_dir,
                issue_number=number,
            )
        except OutboundBodyGuardError as exc:
            logger.warning("local issue #%d body edit refused: %s", number, exc)
            return False
        if matches:
            logger.warning(
                "local issue #%d body edit refused: %s",
                number,
                refusal_summary("edit_issue_body", matches),
            )
            return False
        try:
            text = issue.path.read_bytes().decode("utf-8")
            write_text_atomic(issue.path, rewrite_body(text, body))
        except (OSError, ValueError) as exc:
            # ValueError covers IssueFileError, UnicodeDecodeError, and
            # UnicodeEncodeError from write_text_atomic's encode: a body
            # the file format cannot store is a write failure, so it comes
            # back as False like the rest.
            logger.warning("local issue #%d: could not edit body: %s", number, exc)
            return False
        queue_issue_write(self.repo_root, self.issues_dir, issue.path, "update")
        return True

    # -- LabelsLike --------------------------------------------------------

    def add_issue_label(self, number: int, label: str) -> bool:
        return self._mutate(
            number,
            "labels",
            lambda i: None if label in i.labels else render_flow_list((*i.labels, label)),
        )

    def remove_issue_label(self, number: int, label: str) -> bool:
        return self._mutate(
            number,
            "labels",
            lambda i: (
                render_flow_list(tuple(name for name in i.labels if name != label))
                if label in i.labels
                else None
            ),
        )

    def label_list(self) -> list[dict[str, Any]]:
        names = sorted({name for issue in self._scan().issues for name in issue.labels})
        return [{"name": name} for name in names]

    def label_create(self, label: str, color: str, description: str) -> None:
        # Labels are free-form strings in frontmatter; there is no registry to
        # create one in. Success by definition.
        return None

    def add_pr_label(self, number: int, label: str) -> bool:
        return False

    def remove_pr_label(self, number: int, label: str) -> bool:
        return False

    # -- CommentsLike ------------------------------------------------------

    def issue_comment(self, number: int, body_file: Path) -> None:
        """Append the comment to the issue file, below the comments marker.

        With no remote there is no other operator-facing channel attached to
        the issue itself: the review-ready hand-off (which names the branch to
        review) and the citation-check notice both arrive this way.
        """
        issue = self._scan().by_number().get(number)
        if issue is None:
            raise GitHubError(f"local issue #{number} not found under {self.issues_dir}")
        if self.dry_run:
            return
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            comment = body_file.read_text(encoding="utf-8")
            # Issue #1505: the appended comment persists inside a git-visible
            # issue file in the consumer repo, so the same credential guard
            # that fronts the gh API boundary fronts this write too.
            matches = check_outbound_write(
                surface="issue_comment",
                parts=(("body", comment),),
                repo_root=self.repo_root,
                state_dir=self.state_dir,
                issue_number=number,
            )
            if matches:
                raise GitHubError(refusal_summary("issue_comment", matches))
            text = issue.path.read_bytes().decode("utf-8")
            write_text_atomic(issue.path, append_comment(text, comment, timestamp=stamp))
        except OutboundBodyGuardError as exc:
            raise GitHubError(f"issue_comment #{number}: {exc}") from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise GitHubError(f"local issue #{number}: could not append comment: {exc}") from exc
        # Issue #2434: queue the appended comment so the pass-end commit
        # covers it (same enforcement point as the frontmatter writes).
        queue_issue_write(self.repo_root, self.issues_dir, issue.path, "comment")

    def edit_issue_comment(self, comment_id: str, body: str) -> bool:
        # Local issue-file comments have no stable comment ids; the footer
        # strip lane never runs on this backend (it publishes no PRs), so the
        # unsupported edit is a value rather than an exception.
        return False

    def pr_discussion(
        self,
        pr_number: int,
        surface: Literal["issue_comments", "reviews", "review_comments"] = "issue_comments",
    ) -> list[dict[str, Any]] | None:
        return None

    def pr_comment(self, number: int, body_file: Path) -> None:
        raise GitHubError(_NO_REMOTE)

    def pr_edit(self, number: int, body_file: Path) -> None:
        raise GitHubError(_NO_REMOTE)

    # -- owner members -----------------------------------------------------

    def run(
        self,
        args: list[str],
        *,
        json_output: bool = False,
        allow_failure: bool = False,
        long_call: bool = False,
    ) -> Any:
        """There is no ``gh`` to run. Same failure contract as the real client."""
        if allow_failure:
            return no_remote_result()
        refuse_no_remote("gh " + " ".join(args[:2]))

    # -- RepoMetaLike ------------------------------------------------------

    def name_with_owner(self) -> str:
        return f"local/{self.repo_root.name}"

    def _repo_owner_name(self) -> tuple[str, str]:
        # Not a ``GitHubLike`` member, but ``cli._assert_not_sibling_clone``
        # calls it on whatever client bootstrap produced and reads
        # ``GitHubError`` as "not a GitHub-fleet repo, guard does not apply" --
        # which is the literal truth here.
        raise GitHubError(_NO_REMOTE)

    def compare(self, base: str, head: str) -> dict[str, Any] | None:
        return None

    def compare_diff(self, base: str, head: str) -> str | None:
        return None

    def commit(self, sha: str) -> GitHubRunResult:
        return no_remote_result()

    def invalidate_list_cache(self) -> None:
        return None

    # -- PullRequestsLike / MergeBranchLike / ChecksLike: null object ------

    def pr_create(self, head: str, base: str, title: str, body: str) -> int | None:
        return None

    def pr_view(self, number: int, *, fields: str = "") -> dict[str, Any]:
        # ``{}`` is deliberate: there is no PR to view. The operator verdict
        # path does not need one -- ``record_review`` delegates to
        # ``record_local_review`` on a non-publishing backend (issue #2095),
        # which reads the lane record, not ``pr_view``.
        return {}

    def pr_list(self) -> list[dict[str, Any]]:
        return []

    def pr_list_with_checks(self) -> list[dict[str, Any]]:
        return []

    def pr_diff(self, number: int) -> str:
        return ""

    def pr_commits(self, number: int) -> list[dict[str, Any]] | None:
        return None

    def merged_pr_list(self) -> list[dict[str, Any]]:
        return []

    def merged_prs_for_issue(self, issue_number: int, branch_prefix: str) -> MergedPRSearchResult:
        return MergedPRSearchResult([], ok=True)

    def pr_ready(self, number: int) -> GitHubRunResult:
        return no_remote_result()

    def pr_close(self, number: int) -> GitHubRunResult:
        return no_remote_result()

    def pr_reopen(self, number: int) -> GitHubRunResult:
        return no_remote_result()

    def push_empty_commit(self, branch: str) -> GitHubRunResult:
        return no_remote_result()

    def merge_pr(
        self,
        number: int,
        strategy: str,
        admin: bool = False,
        merge_flags: tuple[str, ...] = (),
    ) -> str:
        raise GitHubError(_NO_REMOTE)

    def delete_branch(self, branch: str) -> bool:
        return False

    def pr_update_branch(self, pr_number: int) -> bool:
        return False

    def branch_protection(self, base: str) -> dict[str, Any] | None:
        return None

    def pr_checks(self, number: int) -> list[dict[str, Any]] | None:
        return None

    def check_run_annotations(self, check_run_id: int) -> list[dict[str, Any]]:
        return []

    def commit_check_runs(self, sha: str) -> list[dict[str, Any]] | None:
        return None

    def actions_job(self, job_id: int) -> dict[str, Any] | None:
        return None

    def check_run(self, check_run_id: int) -> dict[str, Any] | None:
        return None

    def workflow_runs_for_head(self, head_sha: str) -> list[dict[str, Any]] | None:
        return None

    def workflow_runs_for_check_suite(self, check_suite_id: int) -> list[dict[str, Any]] | None:
        return None

    def check_graphql_rate_limit(self, threshold: int = 0) -> tuple[bool, int, int | None]:
        return True, _UNLIMITED_REMAINING, None


def drain_patch_equiv_satisfied(
    github: GitHubLike,
) -> dict[int, tuple[tuple[str, ...], str]]:
    """Pop a backend's collected patch-equivalence satisfactions (issue #1967).

    ``LocalFileGitHub.are_issues_open`` has no event channel, so when the
    patch-equivalence fallback is what lets a closed issue stop blocking,
    the client records it on ``_patch_equiv_satisfied`` -- issue number ->
    (satisfied branch names, base ref). The orchestrator drains that map
    once per pass and emits ``local_blocker_satisfied_by_patch_equivalence``
    for each entry. Returns ``{}`` for any backend that does not collect
    (the remote ``GitHub`` client included) or when nothing new satisfied.
    """
    pending = getattr(github, "_patch_equiv_satisfied", None)
    if not pending:
        return {}
    drained = dict(pending)
    pending.clear()
    return drained


def github_client_for(
    repo_root: Path,
    config: OrchestratorConfig,
    *,
    github: Callable[..., GitHubLike],
    dry_run: bool = False,
) -> GitHubLike:
    """The issue/PR backend this repo's config selects.

    Single point of choice between the real ``gh``-backed client and the
    local-file backend; every ``OrchestratorApp`` construction path goes
    through here so the two cannot drift per call site.

    ``github`` is the real client's constructor, passed by the caller as its
    own module-level ``GitHub`` name -- required, with no default, on purpose.
    ``cli.GitHub`` / ``fleet_dispatch.GitHub`` are the injection seam ~60 tests
    patch (``monkeypatch.setattr(cli, "GitHub", Fake)``); a default bound in
    *this* module's namespace would silently bypass every one of them and run
    real ``gh`` from a test. Resolving the name at the call site keeps the
    seam where it has always been.
    """
    local = config.local_issues
    if not local.enabled:
        return github(repo_root=repo_root, runtime=config.runtime, dry_run=dry_run)
    return LocalFileGitHub(
        repo_root=repo_root,
        issues_dir=repo_root / local.issues_dir,
        dry_run=dry_run,
        state_dir=config.runtime.state_dir,
        branch_prefix=config.dispatch.branch_prefix,
    )
