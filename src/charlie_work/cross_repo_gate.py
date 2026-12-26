from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import markdown_fence
from .cross_repo_gate_candidates import (
    _EMBEDDED_WHITESPACE_RE,
    _PATH_RE,
    _is_dropped_candidate,
    _split_whitespace_candidate,
)
from .cross_repo_gate_shorthand import _is_dotdot_shorthand, _resolve_list_shorthand
from .repo_toplevel import _repo_is_toplevel
from .safe_path import contains
from .subprocess_runner import run_captured

logger = logging.getLogger(__name__)

_CHECK_IGNORE_TIMEOUT_SECONDS = 5

_LS_FILES_TIMEOUT_SECONDS = 15

_DOMAIN_PATH = r"\b(?:[\w-]+\.)+[a-zA-Z]{2,24}/[^\s|`)\]]*"

_EVIDENCE_MARKER_RE = re.compile(
    r"\b(?:authority|evidence|cited\s+in|rationale|provenance)\b",
    re.IGNORECASE,
)

_EVIDENCE_SUFFIX_RE = re.compile(
    r"\b(?:section|rows?)\s+\d+",
    re.IGNORECASE,
)

_WRITE_DESTINATION_MARKER_RE = re.compile(
    r"\b(?:logged\s+to|writes?\s+to|written\s+to|will\s+create|"
    r"creates?|emits?\s+to|appends?\s+to)\b",
    re.IGNORECASE,
)

_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n")

_CLAUSE_BOUNDARY_RE = re.compile(r"[.;,()]")

_CITATION_SECTION_HEADING_RE = re.compile(
    r"^\s*(?:provenance|references|sources|see\s+also)\s*[:.]?\s*$",
    re.IGNORECASE,
)


def _current_clause(text_before_in_paragraph: str) -> str:
    boundaries = list(_CLAUSE_BOUNDARY_RE.finditer(text_before_in_paragraph))
    if not boundaries:
        return text_before_in_paragraph
    return text_before_in_paragraph[boundaries[-1].end() :]


def _nearest_preceding_heading(text_before_in_body: str) -> str | None:
    structure = markdown_fence.scan(text_before_in_body)
    if not structure.headings:
        return None
    return structure.headings[-1].text


def _is_in_citation_section(text_before_in_body: str) -> bool:
    heading = _nearest_preceding_heading(text_before_in_body)
    if heading is None:
        return False
    return bool(_CITATION_SECTION_HEADING_RE.search(heading))


@dataclass(frozen=True)
class CrossRepoGateResult:
    passed: bool
    referenced_paths: tuple[str, ...]
    missing_paths: tuple[str, ...]
    reason: str
    neutral_paths: tuple[str, ...] = ()
    found_in_repo: str | None = None


def extract_referenced_paths(issue_body: str) -> list[str]:
    return [raw for raw, _start, _end in _iter_candidate_matches(issue_body)[0]]


def _strip_non_path_prose(issue_body: str) -> str:
    stripped = re.sub(r"https?://\S+", "", issue_body)
    return re.sub(_DOMAIN_PATH, "", stripped)


def _iter_candidate_matches(issue_body: str) -> tuple[list[tuple[str, int, int]], str]:
    stripped = _strip_non_path_prose(issue_body)
    candidates: list[tuple[str, int, int]] = []
    seen: set[str] = set()
    for match in _PATH_RE.finditer(stripped):
        raw = next((g for g in match.groups() if g is not None), "")
        if not raw:
            continue
        if _EMBEDDED_WHITESPACE_RE.search(raw):
            for piece in _split_whitespace_candidate(raw):
                if piece not in seen:
                    seen.add(piece)
                    candidates.append((piece, match.start(), match.end()))
            continue
        if _is_dropped_candidate(raw):
            continue
        if raw not in seen:
            seen.add(raw)
            candidates.append((raw, match.start(), match.end()))
    return candidates, stripped


def _path_exists_in_repo(
    path_str: str,
    repo_root: Path,
    listing_cache: dict[Path, list[str]] | None = None,
    toplevel_cache: dict[Path, bool] | None = None,
) -> bool:
    resolved = _resolve_within_root(repo_root, path_str)
    if resolved is None:
        return False
    try:
        if resolved.exists():
            return True
    except (OSError, ValueError):
        pass
    if _is_absolute_path(path_str):
        return False
    files: list[str] | None = None
    if listing_cache is not None:
        files = listing_cache.get(repo_root)
    if files is None:
        files = _repo_tracked_files(repo_root, toplevel_cache)
        if listing_cache is not None:
            listing_cache[repo_root] = files
    return _segment_boundary_suffix_match(path_str, files) is not None


def _is_absolute_path(candidate: str) -> bool:
    return Path(candidate).is_absolute() or bool(re.match(r"[\\/]", candidate))


def _resolve_within_root(root: Path, path_str: str) -> Path | None:
    path = Path(path_str)
    if _is_absolute_path(path_str):
        candidate = path
    else:
        candidate = root / path
    try:
        if contains(root, candidate):
            return candidate
    except (OSError, ValueError):
        return None
    return None


def _all_repo_files(repo_root: Path) -> list[str]:
    files: list[str] = []

    def _log_walk_error(exc: OSError) -> None:
        logger.debug(
            "cross_repo_gate: os.walk fallback skipped an unreadable path under %s: %s",
            repo_root,
            exc,
        )

    try:
        for dirpath, dirnames, filenames in os.walk(repo_root, onerror=_log_walk_error):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            for filename in filenames:
                rel = Path(dirpath, filename).relative_to(repo_root).as_posix()
                files.append(rel)
    except OSError:
        return files
    return files


def _repo_tracked_files(
    repo_root: Path, toplevel_cache: dict[Path, bool] | None = None
) -> list[str]:
    if not _repo_is_toplevel(repo_root, toplevel_cache):
        return _all_repo_files(repo_root)
    result = run_captured(
        ["git", "ls-files"],
        cwd=repo_root,
        timeout_seconds=_LS_FILES_TIMEOUT_SECONDS,
    )
    if result.ok:
        return [line.replace("\\", "/") for line in result.stdout.splitlines() if line]
    return _all_repo_files(repo_root)


def _segment_boundary_suffix_match(candidate: str, files: list[str]) -> str | None:
    candidate_posix = candidate.replace("\\", "/").lstrip("/")
    if not candidate_posix:
        return None
    matches = {f for f in files if f == candidate_posix or f.endswith("/" + candidate_posix)}
    if len(matches) == 1:
        return next(iter(matches))
    return None


def _excludes_dispatching_root(root: Path, dispatching_repo_root: Path) -> bool:
    try:
        return contains(root, dispatching_repo_root)
    except (OSError, ValueError):
        return False


def _find_owning_repo(
    path_str: str,
    managed_roots: Mapping[str, Path],
    exclude: str,
    dispatching_repo_root: Path,
    file_listings: dict[str, list[str]],
    toplevel_cache: dict[Path, bool] | None = None,
) -> str | None:
    owners: set[str] = set()
    for repo_name, root in managed_roots.items():
        if repo_name == exclude:
            continue
        if _excludes_dispatching_root(root, dispatching_repo_root):
            continue
        resolved = _resolve_within_root(root, path_str)
        if resolved is not None and resolved.exists():
            owners.add(repo_name)
            continue
        files = file_listings.get(repo_name)
        if files is None:
            files = _repo_tracked_files(root, toplevel_cache)
            file_listings[repo_name] = files
        if _segment_boundary_suffix_match(path_str, files) is not None:
            owners.add(repo_name)
    if len(owners) == 1:
        return next(iter(owners))
    return None


def _is_confirmed_foreign_absolute_path(path_str: str, repo_root: Path) -> bool:
    if not _is_absolute_path(path_str):
        return False
    path = Path(path_str)
    try:
        if contains(repo_root, path):
            return False
        return path.exists()
    except (OSError, ValueError):
        return False


def _paragraph_span(text: str, start: int, end: int) -> tuple[str, str]:
    before_text = text[:start]
    after_text = text[end:]
    para_start = 0
    for m in _PARAGRAPH_BREAK_RE.finditer(before_text):
        para_start = m.end()
    after_match = _PARAGRAPH_BREAK_RE.search(after_text)
    para_end = after_match.start() if after_match else len(after_text)
    return before_text[para_start:], after_text[:para_end]


def _is_context_neutral(before: str, after: str) -> bool:
    clause_before = _current_clause(before)
    if _EVIDENCE_MARKER_RE.search(clause_before) or _EVIDENCE_SUFFIX_RE.search(after):
        return True
    return bool(_WRITE_DESTINATION_MARKER_RE.search(clause_before))


def _is_gitignored(
    candidate: str, repo_root: Path, toplevel_cache: dict[Path, bool] | None = None
) -> bool:
    if not _repo_is_toplevel(repo_root, toplevel_cache):
        return False
    result = run_captured(
        ["git", "check-ignore", "-q", "--", candidate],
        cwd=repo_root,
        timeout_seconds=_CHECK_IGNORE_TIMEOUT_SECONDS,
    )
    return result.returncode == 0


def _split_survivors_and_neutral(
    issue_body: str, repo_root: Path, toplevel_cache: dict[Path, bool] | None = None
) -> tuple[list[tuple[str, str]], list[str]]:
    candidates, stripped = _iter_candidate_matches(issue_body)
    survivors: list[tuple[str, str]] = []
    neutral: list[str] = []
    for raw, start, end in candidates:
        before, after = _paragraph_span(stripped, start, end)
        if _is_dotdot_shorthand(raw):
            neutral.append(raw)
            continue
        resolved = _resolve_list_shorthand(raw, stripped, start)
        effective = resolved if resolved is not None else raw
        if (
            _is_context_neutral(before, after)
            or _is_in_citation_section(stripped[:start])
            or _is_gitignored(effective, repo_root, toplevel_cache)
        ):
            neutral.append(raw)
        else:
            survivors.append((raw, effective))
    return survivors, neutral


def cross_repo_gate(
    issue_body: str,
    repo_root: Path,
    managed_repo_roots: Mapping[str, Path] | None = None,
    dispatching_repo_name: str = "",
) -> CrossRepoGateResult:
    referenced = extract_referenced_paths(issue_body)
    if not referenced:
        return CrossRepoGateResult(
            passed=True,
            referenced_paths=(),
            missing_paths=(),
            reason="no file paths referenced in issue body",
            neutral_paths=(),
        )
    toplevel_verdicts: dict[Path, bool] = {}
    survivors, neutral = _split_survivors_and_neutral(issue_body, repo_root, toplevel_verdicts)
    if not survivors:
        return CrossRepoGateResult(
            passed=True,
            referenced_paths=(),
            missing_paths=(),
            reason=(
                "abstaining: every referenced path was an evidence/authority "
                "citation, a citation-section heading, or a gitignored "
                "runtime artifact, not a dispatch target"
            ),
            neutral_paths=tuple(neutral),
        )
    repo_listings: dict[Path, list[str]] = {}
    missing_pairs = [
        (raw, effective)
        for raw, effective in survivors
        if not _path_exists_in_repo(effective, repo_root, repo_listings, toplevel_verdicts)
    ]
    missing = tuple(raw for raw, _ in missing_pairs)
    if len(missing) < len(survivors):
        return CrossRepoGateResult(
            passed=True,
            referenced_paths=tuple(raw for raw, _ in survivors),
            missing_paths=missing,
            reason="at least one referenced path exists in the target repo",
            neutral_paths=tuple(neutral),
        )
    for raw, effective in missing_pairs:
        if _is_confirmed_foreign_absolute_path(effective, repo_root):
            return CrossRepoGateResult(
                passed=False,
                referenced_paths=tuple(r for r, _ in survivors),
                missing_paths=missing,
                reason=(
                    f"cross_repo_target: {effective!r} is an absolute path "
                    f"outside the target repo ({repo_root}) and exists on "
                    "disk -- positive evidence of a foreign checkout"
                ),
                neutral_paths=tuple(neutral),
            )
    found_in_repo: str | None = None
    if managed_repo_roots:
        file_listings: dict[str, list[str]] = {}
        for raw, effective in missing_pairs:
            owner = _find_owning_repo(
                effective,
                managed_repo_roots,
                dispatching_repo_name,
                repo_root,
                file_listings,
                toplevel_verdicts,
            )
            if owner is not None:
                found_in_repo = owner
                break
    if found_in_repo is None:
        return CrossRepoGateResult(
            passed=True,
            referenced_paths=tuple(raw for raw, _ in survivors),
            missing_paths=missing,
            reason=(
                f"abstaining: {len(missing)} referenced file path(s) are "
                "absent from this repo and were not found under exactly one "
                "other managed fleet repo — not positive evidence of a "
                "cross-repo target"
            ),
            neutral_paths=tuple(neutral),
        )
    return CrossRepoGateResult(
        passed=False,
        referenced_paths=tuple(raw for raw, _ in survivors),
        missing_paths=missing,
        reason=(
            f"cross_repo_target: a referenced file path is absent from the "
            f"target repo ({repo_root}) but found under exactly one other "
            f"managed fleet repo ({found_in_repo!r})"
        ),
        neutral_paths=tuple(neutral),
        found_in_repo=found_in_repo,
    )


def cross_repo_scope_gate(
    issue_title: str,
    issue_body: str,
    dispatching_repo_name: str,
    managed_repo_names: frozenset[str],
) -> CrossRepoGateResult:
    other_repos = managed_repo_names - {dispatching_repo_name}
    if not other_repos:
        return CrossRepoGateResult(
            passed=True,
            referenced_paths=(),
            missing_paths=(),
            reason="no other managed repos in the fleet registry",
        )
    title_lower = issue_title.lower().lstrip()
    for repo_name in sorted(other_repos):
        prefix = f"{repo_name.lower()}:"
        if title_lower.startswith(prefix):
            return CrossRepoGateResult(
                passed=False,
                referenced_paths=(),
                missing_paths=(),
                reason=(
                    f"cross_repo_scope: issue title starts with "
                    f"{repo_name!r}: — the issue's deliverables target "
                    f"{repo_name}, not the dispatching repo "
                    f"({dispatching_repo_name})"
                ),
            )
    return CrossRepoGateResult(
        passed=True,
        referenced_paths=(),
        missing_paths=(),
        reason="issue title does not name another managed repo",
    )


__all__ = [
    "CrossRepoGateResult",
    "cross_repo_gate",
    "cross_repo_scope_gate",
    "extract_referenced_paths",
]
