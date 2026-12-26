from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

__all__ = [
    "Citation",
    "CitationStatus",
    "CitationVerdict",
    "drift_fingerprint",
    "drifted_verdicts",
    "format_verdict_status_cell",
    "parse_citations",
    "verify_citations",
]


class CitationStatus(str, Enum):
    OK = "ok"
    FILE_MISSING = "file_missing"
    OUT_OF_RANGE = "out_of_range"
    EMPTY_LINE = "empty_line"
    STALE_PREFIX = "stale_prefix"
    CONTENT_DRIFT = "content_drift"
    RESOLVED_BY_BASENAME = "resolved_by_basename"
    RESOLVED_BY_SIBLING = "resolved_by_sibling"
    AMBIGUOUS_BASENAME = "ambiguous_basename"


@dataclass(frozen=True)
class Citation:
    raw: str
    path: str
    line: int
    end_line: int


@dataclass(frozen=True)
class CitationVerdict:
    citation: Citation
    status: CitationStatus
    current_line_text: str | None = None
    original_line_text: str | None = None
    resolved_path: str | None = None
    candidates: tuple[str, ...] | None = None


_CITATION_RE = re.compile(
    r"(?<![\w/.:-])"
    r"(?P<path>(?:[\w./-]+/)?[\w-]+\.\w{1,6})"
    r":(?P<start>\d{1,6})"
    r"(?:-(?P<end>\d{1,6}))?"
    r"(?![\d])"
)
_SHA_RE = re.compile(r"(?<![\w])(?P<sha>[0-9a-f]{7,40})(?![\w])", re.IGNORECASE)


def parse_citations(body: str) -> list[Citation]:
    seen: set[tuple[str, int, int]] = set()
    out: list[Citation] = []
    for m in _CITATION_RE.finditer(body):
        path = m.group("path")
        start = int(m.group("start"))
        end_s = m.group("end")
        end = int(end_s) if end_s is not None else start
        if end < start:
            continue
        key = (path, start, end)
        if key in seen:
            continue
        seen.add(key)
        out.append(Citation(raw=m.group(0), path=path, line=start, end_line=end))
    return out


def _git_ls_files(repo_root: Path) -> list[Path] | None:
    from .subprocess_runner import run_captured

    res = run_captured(["git", "ls-files"], cwd=repo_root, timeout_seconds=15)
    if not res.ok or not res.stdout.strip():
        return None
    out: list[Path] = []
    for line in res.stdout.splitlines():
        rel = line.strip()
        if rel:
            out.append(repo_root / rel)
    return out if out else None


def _walk_tree_files(repo_root: Path) -> list[Path]:
    out: list[Path] = []
    for p in repo_root.rglob("*"):
        if p.is_file() and ".git" not in p.parts:
            out.append(p)
    return out


def _build_basename_index(repo_root: Path) -> dict[str, list[Path]]:
    paths = _git_ls_files(repo_root)
    if paths is None:
        paths = _walk_tree_files(repo_root)
    index: dict[str, list[Path]] = {}
    for p in paths:
        index.setdefault(p.name, []).append(p)
    return index


def _literal_resolve(path: str, repo_root: Path) -> Path | None:
    p = Path(path)
    if not p.is_absolute():
        p = repo_root / path
    if p.is_file():
        return p
    return None


def _literal_path_exists(path: str, repo_root: Path) -> bool:
    p = Path(path)
    if not p.is_absolute():
        p = repo_root / path
    return p.is_file()


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="surrogateescape").splitlines()
    except OSError:
        return []


def _repo_relative_posix(path: Path, repo_root: Path) -> str | None:
    try:
        return str(path.relative_to(repo_root)).replace("\\", "/")
    except ValueError:
        return None


def _sibling_evidence(
    literal_resolves: list[Path | None], repo_root: Path
) -> tuple[frozenset[str], frozenset[str]]:
    paths: set[str] = set()
    dirs: set[str] = set()
    for lit in literal_resolves:
        if lit is None:
            continue
        rel = _repo_relative_posix(lit, repo_root)
        if rel is None:
            continue
        paths.add(rel)
        parent = rel.rpartition("/")[0]
        if parent:
            dirs.add(parent)
    return frozenset(paths), frozenset(dirs)


def _pick_sibling_candidate(
    matches: list[Path],
    repo_root: Path,
    sibling_paths: frozenset[str],
    sibling_dirs: frozenset[str],
) -> Path | None:
    rel_by_match = [(m, _repo_relative_posix(m, repo_root)) for m in matches]
    by_path = [m for m, rel in rel_by_match if rel is not None and rel in sibling_paths]
    if len(by_path) == 1:
        return by_path[0]
    by_dir = [
        m for m, rel in rel_by_match if rel is not None and rel.rpartition("/")[0] in sibling_dirs
    ]
    if len(by_dir) == 1:
        return by_dir[0]
    return None


def verify_citations(
    body: str,
    repo_root: Path,
    *,
    commit_sha: str | None = None,
    fetch_file_lines_at_commit: Callable[[str, str], list[str] | None] | None = None,
) -> list[CitationVerdict]:
    citations = parse_citations(body)
    literal_resolves: list[Path | None] = [_literal_resolve(c.path, repo_root) for c in citations]
    sibling_paths, sibling_dirs = _sibling_evidence(literal_resolves, repo_root)
    verdicts: list[CitationVerdict] = []
    current_lines_cache: dict[str, list[str]] = {}
    at_commit_cache: dict[str, list[str] | None] = {}
    basename_index: dict[str, list[Path]] | None = None
    if any(not Path(c.path).is_absolute() for c in citations):
        basename_index = _build_basename_index(repo_root)

    for cite, literal in zip(citations, literal_resolves):
        sibling_resolved = False
        if literal is not None:
            resolved = literal
            basename_resolved = False
        else:
            base = Path(cite.path).name
            matches = basename_index.get(base, []) if basename_index is not None else []
            if not matches:
                verdicts.append(CitationVerdict(cite, CitationStatus.FILE_MISSING))
                continue
            if len(matches) > 1:
                sibling_pick = _pick_sibling_candidate(
                    matches, repo_root, sibling_paths, sibling_dirs
                )
                if sibling_pick is not None:
                    resolved = sibling_pick
                    basename_resolved = True
                    sibling_resolved = True
                else:
                    candidates = tuple(
                        str(p.relative_to(repo_root)).replace("\\", "/") for p in matches
                    )
                    verdicts.append(
                        CitationVerdict(
                            cite,
                            CitationStatus.AMBIGUOUS_BASENAME,
                            candidates=candidates,
                        )
                    )
                    continue
            else:
                resolved = matches[0]
                basename_resolved = True
            if "/" in cite.path:
                verdicts.append(
                    CitationVerdict(
                        cite,
                        CitationStatus.STALE_PREFIX,
                        resolved_path=str(resolved),
                    )
                )
                continue
        cache_key = str(resolved)
        if cache_key not in current_lines_cache:
            current_lines_cache[cache_key] = _read_lines(resolved)
        lines = current_lines_cache[cache_key]
        n = len(lines)
        if cite.line < 1 or cite.end_line > n:
            verdicts.append(CitationVerdict(cite, CitationStatus.OUT_OF_RANGE))
            continue
        current_slice = "\n".join(lines[cite.line - 1 : cite.end_line])
        if not current_slice.strip():
            verdicts.append(
                CitationVerdict(cite, CitationStatus.EMPTY_LINE, current_line_text=current_slice)
            )
            continue
        original_slice: str | None = None
        if commit_sha and fetch_file_lines_at_commit is not None:
            if cite.path not in at_commit_cache:
                at_commit_cache[cite.path] = fetch_file_lines_at_commit(cite.path, commit_sha)
            at_commit = at_commit_cache[cite.path]
            if at_commit is not None and 1 <= cite.end_line <= len(at_commit):
                original_slice = "\n".join(at_commit[cite.line - 1 : cite.end_line])
        if original_slice is not None and original_slice != current_slice:
            verdicts.append(
                CitationVerdict(
                    cite,
                    CitationStatus.CONTENT_DRIFT,
                    current_line_text=current_slice,
                    original_line_text=original_slice,
                )
            )
            continue
        if basename_resolved:
            status = (
                CitationStatus.RESOLVED_BY_SIBLING
                if sibling_resolved
                else CitationStatus.RESOLVED_BY_BASENAME
            )
            verdicts.append(
                CitationVerdict(
                    cite,
                    status,
                    current_line_text=current_slice,
                    resolved_path=str(resolved),
                )
            )
        else:
            verdicts.append(
                CitationVerdict(cite, CitationStatus.OK, current_line_text=current_slice)
            )
    return verdicts


_NON_DRIFT = frozenset(
    {
        CitationStatus.OK,
        CitationStatus.RESOLVED_BY_BASENAME,
        CitationStatus.RESOLVED_BY_SIBLING,
    }
)


def drifted_verdicts(verdicts: list[CitationVerdict]) -> list[CitationVerdict]:
    return [v for v in verdicts if v.status not in _NON_DRIFT]


def drift_fingerprint(verdicts: list[CitationVerdict]) -> str:
    parts = sorted(
        f"{v.citation.path}:{v.citation.line}-{v.citation.end_line}:{v.status.value}"
        for v in drifted_verdicts(verdicts)
    )
    if not parts:
        return ""
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()


def format_verdict_status_cell(v: CitationVerdict) -> str:
    cell = v.status.value
    if v.resolved_path:
        resolved_display = v.resolved_path.replace("\\", "/")
        cell = f"{cell} (now at `{resolved_display}`)"
    if v.candidates:
        joined = ", ".join(f"`{c}`" for c in v.candidates)
        cell = (
            f"{cell} -- ambiguous basename, candidates: {joined}. "
            "Disambiguate the citation with a directory prefix."
        )
    return cell
