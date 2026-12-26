from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .review_decision import _round_history_entries
from .unified_diff import iter_diff_files

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@(.*)$")


def _normalize_hunk_line(line: str) -> str:
    match = _HUNK_HEADER_RE.match(line)
    if match is None:
        return line
    return f"@@ @@{match.group(1)}"


@dataclass(frozen=True)
class PRInterdiff:
    changed: tuple[str, ...] = ()
    unchanged: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    text: str = ""

    @property
    def file_count(self) -> int:
        return len(self.changed)

    @property
    def line_count(self) -> int:
        if not self.text:
            return 0
        return len(self.text.splitlines())


def split_diff_sections(diff: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    for part in diff.split("\ndiff --git"):
        if not part.strip():
            continue
        if not part.startswith("diff --git"):
            part = "diff --git" + part
        new_path: str | None = None
        for line in part.splitlines():
            if line.startswith("+++ b/"):
                new_path = line[6:]
                break
        if new_path is None:
            continue
        sections.setdefault(new_path, part)
    return sections


def _normalized_bodies(diff: str) -> dict[str, str]:
    bodies: dict[str, str] = {}
    for filename, _is_new_file, hunk_lines in iter_diff_files(diff):
        bodies.setdefault(filename, "\n".join(_normalize_hunk_line(line) for line in hunk_lines))
    return bodies


def build_pr_interdiff(prior_diff: str, new_diff: str) -> PRInterdiff:
    prior_sections = split_diff_sections(prior_diff)
    new_sections = split_diff_sections(new_diff)
    prior_normalized = _normalized_bodies(prior_diff)
    new_normalized = _normalized_bodies(new_diff)

    changed: list[str] = []
    unchanged: list[str] = []
    chunks: list[str] = []
    for path, section in new_sections.items():
        if new_normalized.get(path) != prior_normalized.get(path):
            changed.append(path)
            chunks.append(section)
        else:
            unchanged.append(path)
    removed = sorted(path for path in prior_sections if path not in new_sections)
    text = "\n".join(chunks)
    if text and not text.endswith("\n"):
        text += "\n"
    return PRInterdiff(
        changed=tuple(changed),
        unchanged=tuple(sorted(unchanged)),
        removed=tuple(removed),
        text=text,
    )


def read_optional(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def archive_round_diff(pr_dir: Path, round_dir: Path) -> Path | None:
    live_diff = read_optional(pr_dir / "diff.patch")
    if live_diff is None:
        return None
    from .rework_prompts import _write_text_atomic

    try:
        _write_text_atomic(round_dir / "diff.patch", live_diff)
    except OSError:
        return None
    return round_dir / "diff.patch"


def has_terminal_decision(prior_decision: Mapping[str, Any] | None) -> bool:
    return isinstance(prior_decision, Mapping) and prior_decision.get("decision") not in (
        "pending",
        None,
        "missing",
    )


def is_round2_review(prior_decision: Mapping[str, Any] | None) -> bool:
    return has_terminal_decision(prior_decision) and bool(
        prior_decision and prior_decision.get("reviewed_head_sha")
    )


@dataclass(frozen=True)
class IncrementalInputs:
    prior_diff: str = ""
    new_diff: str = ""
    fallback_reason: str | None = None

    @property
    def usable(self) -> bool:
        return self.fallback_reason is None


FALLBACK_NO_ARCHIVED_DIFF = "no_archived_diff"
FALLBACK_ARCHIVE_READ_FAILED = "archive_read_failed"


def load_incremental_inputs(
    pr_dir: Path, entries: list[tuple[int, dict[str, Any]]]
) -> IncrementalInputs:
    if not entries:
        return IncrementalInputs(fallback_reason=FALLBACK_NO_ARCHIVED_DIFF)
    archived_diff_path = pr_dir / "rounds" / f"round-{entries[-1][0]}" / "diff.patch"
    try:
        archived_present = archived_diff_path.exists()
    except OSError:
        archived_present = True
    if not archived_present:
        return IncrementalInputs(fallback_reason=FALLBACK_NO_ARCHIVED_DIFF)
    prior_diff = read_optional(archived_diff_path)
    new_diff = read_optional(pr_dir / "diff.patch")
    if prior_diff is None or new_diff is None:
        return IncrementalInputs(fallback_reason=FALLBACK_ARCHIVE_READ_FAILED)
    return IncrementalInputs(prior_diff=prior_diff, new_diff=new_diff)


def classify_review_round_kind(
    pr_dir: Path,
    prior_decision: dict[str, Any] | None,
    new_head_sha: str | None,
    *,
    incremental_enabled: bool,
    is_round2_review: bool,
) -> str | None:
    if not incremental_enabled:
        return None
    if not is_round2_review:
        return "first"
    entries = _round_history_entries(pr_dir / "rounds", fallback_decision=prior_decision)
    prior_head_sha = str(entries[-1][1].get("reviewed_head_sha") or "") if entries else ""
    if prior_head_sha and new_head_sha and prior_head_sha == new_head_sha:
        return "fallback"
    return "incremental" if load_incremental_inputs(pr_dir, entries).usable else "fallback"


def count_interdiff(pr_dir: Path) -> tuple[int, int]:
    text = read_optional(pr_dir / "interdiff.patch")
    if not text or not text.strip():
        return (0, 0)
    return (len(split_diff_sections(text)), len(text.splitlines()))


def render_incremental_review_procedure(diff_path: str) -> str:
    return f"""
## Incremental review procedure

This is an incremental re-review round. The interdiff referenced in the prior
review section above is PR-relative: it is built from the previous round's
archived diff (itself a full PR diff relative to its own merge-base), so it
contains no base-merge noise. Proceed as follows:

1. Re-check every finding in the prior review section above and give each one
   an explicit status in your summary: resolved, still present, or regressed.
   Every prior finding gets an explicit status -- do not silently drop any.
2. Review each file in `interdiff.patch` (the files changed since the last
   round) in full.
3. Open the full `{diff_path}` only to understand context the changed files
   depend on. Do not re-review the unchanged files.
4. Unchanged files keep the earlier round's assessment unless a changed file
   affects them; when one does, say so in your summary.
"""


def round_kind_from_record(pr_state: Mapping[str, Any]) -> str | None:
    value = pr_state.get("review_round_kind")
    return value if isinstance(value, str) else None


def round_info_from_record(pr_state: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "review_round_kind": round_kind_from_record(pr_state),
        "review_interdiff_files": int(pr_state.get("review_interdiff_files", 0) or 0),
        "review_interdiff_lines": int(pr_state.get("review_interdiff_lines", 0) or 0),
    }


def round_kind_stamp(
    round_kind: str | None, interdiff_files: int, interdiff_lines: int
) -> dict[str, Any]:
    if round_kind is None:
        return {}
    return {
        "review_round_kind": round_kind,
        "review_interdiff_files": interdiff_files,
        "review_interdiff_lines": interdiff_lines,
    }


def round_kinds_for(
    prs: Mapping[str, Mapping[str, Any]], pr_numbers: Iterable[int]
) -> dict[str, str | None]:
    return {str(pr): round_kind_from_record(prs.get(str(pr), {})) for pr in pr_numbers}


def base_turn_cap(pr_state: Mapping[str, Any], cfg: Any) -> int:
    if (
        round_kind_from_record(pr_state) == "incremental"
        and bool(cfg.incremental_review)
        and int(cfg.incremental_review_max_turns) > 0
    ):
        return int(cfg.incremental_review_max_turns)
    return int(cfg.review_max_turns)


@dataclass(frozen=True)
class PacketRoundFacts:
    kind: str | None = None
    interdiff_files: int = 0
    interdiff_lines: int = 0
    procedure: str = ""

    @property
    def stamp(self) -> dict[str, Any]:
        return round_kind_stamp(self.kind, self.interdiff_files, self.interdiff_lines)


def packet_round_facts(
    pr_dir: Path,
    prior_decision: dict[str, Any] | None,
    new_head_sha: str | None,
    *,
    cfg: Any,
) -> PacketRoundFacts:
    round_kind = classify_review_round_kind(
        pr_dir,
        prior_decision,
        new_head_sha,
        incremental_enabled=bool(cfg.incremental_review),
        is_round2_review=is_round2_review(prior_decision),
    )
    if round_kind is None:
        return PacketRoundFacts()
    interdiff_files, interdiff_lines = count_interdiff(pr_dir)
    procedure = (
        render_incremental_review_procedure(str(pr_dir / "diff.patch"))
        if round_kind == "incremental"
        else ""
    )
    return PacketRoundFacts(round_kind, interdiff_files, interdiff_lines, procedure)
