"""AC-1b findings-actionability measurement harness."""

from __future__ import annotations

import argparse
import builtins
import copy
import io
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_FALLBACK_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_FALLBACK_SRC) not in sys.path:
    sys.path.insert(0, str(_FALLBACK_SRC))

from charlie_work.rescue_review import LEGACY_VACUOUS_SUMMARY  # noqa: E402
from charlie_work.global_config import load_layered_config  # noqa: E402
from charlie_work.paths import RepoNotFoundError, find_repo_root, runtime_paths  # noqa: E402
from charlie_work.workflow import _render_required_changes_section  # noqa: E402

_SOURCE_EXTENSIONS = (
    "py",
    "md",
    "json",
    "yml",
    "yaml",
    "toml",
    "ps1",
    "sh",
    "js",
    "ts",
    "tsx",
    "jsx",
    "cfg",
    "ini",
    "txt",
    "html",
    "css",
    "sql",
)
_EXT_ALTERNATION = "|".join(_SOURCE_EXTENSIONS)

_FILE_PATH_RE = re.compile(
    r"(?:[\w.\-]+/)+[\w.\-]+\.(?:" + _EXT_ALTERNATION + r")\b"
    r"|\b[\w\-]+\.(?:" + _EXT_ALTERNATION + r")\b"
)

_CODE_SYMBOL_RE = re.compile(
    r"`[A-Za-z_][A-Za-z0-9_.]*`"
    r"|\b[A-Za-z_][A-Za-z0-9_]*\("
)

_BUILTIN_NAMES = frozenset(name for name in dir(builtins) if not name.startswith("_"))


def _is_builtin_call(match_text: str) -> bool:
    return match_text.endswith("(") and match_text[:-1] in _BUILTIN_NAMES


_LINE_NUMBER_RE = re.compile(
    r":\d{1,6}\b"
    r"|\bline\s+\d+\b"
    r"|\bL\d+\b"
)

_REFERENT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("file_path", _FILE_PATH_RE),
    ("code_symbol", _CODE_SYMBOL_RE),
    ("line_number", _LINE_NUMBER_RE),
)


def find_concrete_referents(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for kind, pattern in _REFERENT_PATTERNS:
        for m in pattern.finditer(text):
            match_text = m.group(0)
            if kind == "code_symbol" and _is_builtin_call(match_text):
                continue
            found.append((kind, match_text))
    return found


def is_actionable(text: str) -> bool:
    return bool(find_concrete_referents(text))


_FENCED_BLOCK_RE = re.compile(r"```(?:\w+)?\n(.*?)```", re.DOTALL)
_BULLET_LINE_RE = re.compile(r"^-\s+(.*)$", re.MULTILINE)


def extract_scoreable_body(rendered_section: str) -> str:
    fenced = _FENCED_BLOCK_RE.findall(rendered_section)
    if fenced:
        return "\n".join(fenced)
    bullets = _BULLET_LINE_RE.findall(rendered_section)
    if bullets:
        return "\n".join(bullets)
    return "\n".join(
        line for line in rendered_section.splitlines() if not line.strip().startswith("#")
    )


CROSS_FAMILY_COLLAPSE = "cross_family_generic_collapse"
SYNTHETIC_CI_FAILURE = "synthetic_ci_failure"
REAL_REVIEWER_PROSE = "real_reviewer_prose"
CATEGORY_ORDER = (CROSS_FAMILY_COLLAPSE, SYNTHETIC_CI_FAILURE, REAL_REVIEWER_PROSE)


def derive_cross_family_collapse_sentinel() -> str:
    return LEGACY_VACUOUS_SUMMARY


_SYNTHETIC_CI_FAILURE_RE = re.compile(r"^CI failed on .+; push a fix$")


def classify_verdict(summary: str, sentinel: str) -> str:
    stripped = (summary or "").strip()
    if stripped == sentinel:
        return CROSS_FAMILY_COLLAPSE
    if _SYNTHETIC_CI_FAILURE_RE.match(stripped):
        return SYNTHETIC_CI_FAILURE
    return REAL_REVIEWER_PROSE


@dataclass(frozen=True)
class Verdict:
    pr_dir: str
    path: Path
    decision: dict[str, Any]


def discover_request_changes_verdicts(prs_dir: Path) -> list[Verdict]:
    verdicts: list[Verdict] = []
    for path in sorted(prs_dir.glob("pr-*/review-decision.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"WARNING: could not read {path}: {exc}", file=sys.stderr)
            continue
        if not isinstance(data, dict) or data.get("decision") != "request_changes":
            continue
        verdicts.append(Verdict(pr_dir=path.parent.name, path=path, decision=data))
    return verdicts


def run_self_test() -> bool:
    positive = "See src/charlie_work/workflow.py:3678 in `_render_required_changes_section`."
    negative = "Cross-family review found BLOCKER/MAJOR findings"
    pos_referents = find_concrete_referents(positive)
    neg_referents = find_concrete_referents(negative)
    ok = bool(pos_referents) and not neg_referents

    print("=== Self-test: actionability detector controls ===")
    print(f"  positive control text : {positive!r}")
    print(f"    referents found     : {pos_referents}")
    print(f"    actionable          : {bool(pos_referents)}  (expected True)")
    print(f"  negative control text : {negative!r}")
    print(f"    referents found     : {neg_referents}")
    print(f"    actionable          : {bool(neg_referents)}  (expected False)")
    print(f"  SELF-TEST: {'PASSED' if ok else 'FAILED'}")
    print()
    return ok


def run_mutation_checks(sample_decision: dict[str, Any]) -> bool:
    print("=== Mutation check 1: monkeypatch `summary` only (as literally specified) ===")
    before = _render_required_changes_section(sample_decision)
    mutated_summary = copy.deepcopy(sample_decision)
    mutated_summary["summary"] = "See src/charlie_work/workflow.py:3678 for details."
    after = _render_required_changes_section(mutated_summary)
    moved = before != after
    print(f"  rendered before                : {before!r}")
    print(f"  rendered after (summary edited) : {after!r}")
    print(f"  count moved                     : {moved}")
    if not moved:
        sample_has_changes = bool(
            isinstance(sample_decision.get("required_changes"), list)
            and sample_decision["required_changes"]
        )
        if sample_has_changes:
            print(
                "  EXPECTED: the real renderer reads `required_changes` first, so\n"
                "  a summary-only mutation does not move the output when the\n"
                "  structured list is non-empty."
            )
        else:
            print(
                "  EXPECTED on this PRE-F1 checkout: _render_required_changes_section\n"
                '  early-returns "" whenever `required_changes` is empty, WITHOUT\n'
                "  ever consulting `summary` -- so a summary-only mutation cannot\n"
                "  move anything before F1 lands. This null result IS itself\n"
                "  evidence of the exact defect this harness measures (plan\n"
                "  section 2.1), not a broken check."
            )
    print()

    print(
        "=== Mutation check 2: mutate `required_changes` (the field the real\n"
        "    renderer reads first), through the REAL unmodified renderer ==="
    )
    mutated_rc = copy.deepcopy(sample_decision)
    mutated_rc["required_changes"] = ["Fix the null check in src/charlie_work/workflow.py:3700"]
    rendered2 = _render_required_changes_section(mutated_rc)
    body2 = extract_scoreable_body(rendered2)
    referents2 = find_concrete_referents(body2)
    actionable2 = bool(referents2)
    print(f"  rendered section : {rendered2!r}")
    print(f"  referents found  : {referents2}")
    print(f"  actionable       : {actionable2}  (expected True)")
    check2_ok = actionable2
    if not check2_ok:
        print(
            "  MUTATION CHECK 2 FAILED -- harness did not flag an obviously actionable referent."
        )
    print()
    return check2_ok


def project_f1_rendering(decision: dict[str, Any]) -> str:
    if decision.get("decision") != "request_changes":
        return ""
    required_changes = decision.get("required_changes")
    if isinstance(required_changes, list) and required_changes:
        lines = ["## Required changes", ""]
        for change in required_changes:
            text = str(change).strip()
            if text:
                lines.append(f"- {text}")
        return "\n".join(lines)
    summary = (decision.get("summary") or "").strip()
    if not summary:
        return ""
    return "## Required changes (fallback: reviewer summary)\n\n```md\n" + summary + "\n```\n"


def _renderer_has_f1_summary_fallback() -> bool:
    probe: dict[str, Any] = {
        "decision": "request_changes",
        "required_changes": [],
        "summary": "Probe summary containing `src/charlie_work/workflow.py:1`.",
    }
    return bool(_render_required_changes_section(probe).strip())


@dataclass
class CategoryStats:
    total: int = 0
    ac1_non_empty: int = 0
    ac1b_actionable: int = 0
    projected_ac1b_actionable: int = 0
    rows: list[str] = field(default_factory=list)


def resolve_code_sha() -> str | None:
    import charlie_work

    pkg_dir = Path(charlie_work.__file__).resolve().parent
    code_root = pkg_dir.parent.parent
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=code_root,
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        type=Path,
        default=None,
        help=(
            "Repo whose .var/<state_dir>/prs holds the review-decision.json "
            "corpus (normally the long-running main checkout, not this "
            "script's own worktree -- .var is gitignored runtime state)."
        ),
    )
    args = parser.parse_args()

    try:
        data_repo_root = find_repo_root(args.repo, explicit=args.repo is not None)
    except RepoNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    config = load_layered_config(data_repo_root)
    prs_dir = runtime_paths(data_repo_root, config.runtime.state_dir).prs
    code_sha = resolve_code_sha()

    show_projection = not _renderer_has_f1_summary_fallback()

    print("=" * 78)
    print("AC-1b findings-actionability measurement harness")
    print("=" * 78)
    print(f"  code under test (charlie_work src) pinned at SHA: {code_sha or 'UNKNOWN'}")
    print(f"  corpus directory                                : {prs_dir}")
    print(
        f"  projection column                               : "
        f"{'suppressed (real F1 renderer in use)' if not show_projection else 'shown (pre-F1 renderer; local stand-in)'}"
    )
    print()

    self_test_ok = run_self_test()

    verdicts = discover_request_changes_verdicts(prs_dir)
    print("=== Corpus discovery ===")
    print(f"  request_changes verdicts found: {len(verdicts)}")
    if not verdicts:
        print(
            "  ERROR: zero verdicts found. Per verification discipline, an empty\n"
            "  result is a claim about the query, not the world -- this is NOT\n"
            "  being reported as '0/0 pass'. Check --repo and the corpus path\n"
            "  printed above before trusting any report from this run."
        )
        return 1
    print()

    mutation_ok = run_mutation_checks(verdicts[0].decision)

    try:
        sentinel: str | None = derive_cross_family_collapse_sentinel()
    except RuntimeError as exc:
        print(f"ERROR deriving cross-family sentinel: {exc}", file=sys.stderr)
        sentinel = None
    sentinel_ok = sentinel is not None

    print("=== Sentinel derivation ===")
    print(f"  cross-family generic-collapse sentinel: {sentinel!r}")
    print(f"  derivation OK: {sentinel_ok}")
    print()

    stats: dict[str, CategoryStats] = {c: CategoryStats() for c in CATEGORY_ORDER}
    stats["UNKNOWN_provenance_unavailable"] = CategoryStats()

    for v in verdicts:
        summary = v.decision.get("summary") or ""
        category = (
            classify_verdict(summary, sentinel)
            if sentinel is not None
            else "UNKNOWN_provenance_unavailable"
        )
        cat_stats = stats[category]
        cat_stats.total += 1

        rendered = _render_required_changes_section(v.decision)
        ac1_pass = bool(rendered.strip())
        if ac1_pass:
            cat_stats.ac1_non_empty += 1

        body = extract_scoreable_body(rendered)
        referents = find_concrete_referents(body)
        ac1b_pass = bool(referents)
        if ac1b_pass:
            cat_stats.ac1b_actionable += 1

        projected_referents: list[tuple[str, str]] = []
        if show_projection:
            projected_rendered = project_f1_rendering(v.decision)
            projected_body = extract_scoreable_body(projected_rendered)
            projected_referents = find_concrete_referents(projected_body)
            if projected_referents:
                cat_stats.projected_ac1b_actionable += 1

        if referents:
            referent_source = "baseline"
            referent_pool = referents
        elif show_projection and projected_referents:
            referent_source = "projected"
            referent_pool = projected_referents
        else:
            referent_source = "baseline"
            referent_pool = []
        referent_preview = ", ".join(f"{k}:{s!r}" for k, s in referent_pool[:3])
        proj_part = f"proj_AC1b={bool(projected_referents)!s:<5}  " if show_projection else ""
        cat_stats.rows.append(
            f"    {v.pr_dir:>10}  len(summary)={len(summary):>5}  "
            f"AC1={ac1_pass!s:<5}  AC1b={ac1b_pass!s:<5}  "
            f"{proj_part}"
            f"referents[{referent_source}]=[{referent_preview}]"
        )

    print("=== Results BY CATEGORY (never a single aggregate) ===")
    header = f"{'category':<32} {'count':>6} {'AC-1 (non-empty)':>18} {'AC-1b (actionable)':>20}"
    if show_projection:
        header += f" {'proj. post-F1 AC-1b':>20}"
    print(header)
    total_all = total_ac1 = total_ac1b = total_proj = 0
    for category in (*CATEGORY_ORDER, "UNKNOWN_provenance_unavailable"):
        s = stats[category]
        if s.total == 0 and category == "UNKNOWN_provenance_unavailable":
            continue
        row = f"{category:<32} {s.total:>6} {s.ac1_non_empty:>18} {s.ac1b_actionable:>20}"
        if show_projection:
            row += f" {s.projected_ac1b_actionable:>20}"
        print(row)
        total_all += s.total
        total_ac1 += s.ac1_non_empty
        total_ac1b += s.ac1b_actionable
        total_proj += s.projected_ac1b_actionable
    total_row = (
        f"{'TOTAL (sum, not a substitute for the rows above)':<32} {total_all:>6} "
        f"{total_ac1:>18} {total_ac1b:>20}"
    )
    if show_projection:
        total_row += f" {total_proj:>20}"
    print(total_row)
    print()

    print("=== Per-verdict detail ===")
    for category in (*CATEGORY_ORDER, "UNKNOWN_provenance_unavailable"):
        s = stats[category]
        if s.total == 0:
            continue
        print(f"  -- {category} ({s.total}) --")
        for row in s.rows:
            print(row)
    print()

    print("=== Summary ===")
    print(f"  self-test passed        : {self_test_ok}")
    print(f"  mutation check 2 passed : {mutation_ok}")
    print(f"  sentinel derivation OK  : {sentinel_ok}")
    print(f"  corpus size             : {total_all}")
    if show_projection:
        print(
            "  Baseline AC-1 / AC-1b are measured against the REAL production\n"
            "  renderer at the pinned SHA above. 'proj. post-F1 AC-1b' is a\n"
            "  diagnostic projection using a local stand-in for F1's contract\n"
            "  (NOT the real F1 code) -- re-run this unmodified script against\n"
            "  the real post-F1 checkout to get the authoritative post-fix number."
        )
    else:
        print(
            "  Baseline AC-1 / AC-1b are measured against the REAL production\n"
            "  renderer at the pinned SHA above. The diagnostic 'proj. post-F1\n"
            "  AC-1b' projection is suppressed because the real F1 renderer is\n"
            "  already in use."
        )
    return 0 if (self_test_ok and mutation_ok and sentinel_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
