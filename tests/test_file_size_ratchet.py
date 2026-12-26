from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from charlie_work.ratchet_baseline import BaselineFormatError, load_count_baseline

from _ratchet_constants import MARK_QUANTUM as MARK_QUANTUM

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BASELINE_PATH = _REPO_ROOT / "file_size_ratchet_baseline"

FILE_SIZE_CAP = 800

_EXTRACTION_REMEDY = (
    "New code must not land in an over-cap monolith. Extract it into a domain "
    "module under src/charlie_work/ and re-export it through workflow.py's "
    "facade import block -- the pattern the #1283 Phase-A extraction lineage "
    "established (see the .dispatch_selection / .escalation / .verdict_parsing "
    "/ .rework_prompts / .ci_findings / .backlog_reachability / "
    ".stalled_review_reap `from .X import (...)  # noqa: F401 (deliberate "
    "re-export)` blocks at the top of src/charlie_work/workflow.py). A "
    "byte-identical extraction shrinks the source file and passes this ratchet "
    "trivially. After the extraction, run "
    "`python scripts/refresh_file_size_ratchet.py` and commit the resulting "
    "`file_size_ratchet_baseline/` entry tightening in this PR -- the script's "
    "default mode is lower-only (never raises a mark), so it is safe to run "
    "mid-PR: same-bucket shrinks produce no diff, and cross-bucket shrinks "
    "write the deterministic quantized value, so concurrent shrink PRs "
    "converge byte-identically (#1495). To record a deliberate, reviewed exception (e.g. a new "
    "extraction that is itself over the cap), edit the file's entry under "
    "file_size_ratchet_baseline/ directly as a reviewed change in the PR. "
    "When raising a mark, raise it to the NEXT MULTIPLE OF 200 (MARK_QUANTUM) "
    "above the new line count -- never the exact count -- so concurrent PRs "
    "bumping the same file write the identical value. If a baseline entry "
    "still conflicts on merge, take the larger value."
)


def _tracked_py_line_counts(repo_root: Path) -> dict[str, int]:
    out = subprocess.run(
        ["git", "ls-files", "*.py"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if out.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {out.stderr.strip()}")
    counts: dict[str, int] = {}
    for line in out.stdout.splitlines():
        if not line.endswith(".py"):
            continue
        path = repo_root / line
        if not path.exists():
            counts[line] = 0
            continue
        counts[line] = len(path.read_text(encoding="utf-8").splitlines())
    return counts


def _file_size_violations(
    actual_counts: dict[str, int], baseline: dict[str, int], cap: int
) -> list[tuple[str, int, int]]:
    covered = set(baseline) | {p for p, n in actual_counts.items() if n > cap}
    violations: list[tuple[str, int, int]] = []
    for path in covered:
        actual = actual_counts.get(path, 0)
        mark = baseline.get(path, 0)
        if actual > mark:
            violations.append((path, mark, actual))
    return sorted(violations)


def test_ratchet_passes_when_count_holds_or_shrinks() -> None:
    baseline = {"src/charlie_work/workflow.py": 25442, "src/charlie_work/reconcile.py": 2952}
    holds = dict(baseline)
    shrinks = {"src/charlie_work/workflow.py": 25441, "src/charlie_work/reconcile.py": 2000}

    assert _file_size_violations(holds, baseline, FILE_SIZE_CAP) == []
    assert _file_size_violations(shrinks, baseline, FILE_SIZE_CAP) == []


def test_ratchet_fails_when_count_increases() -> None:
    baseline = {"src/charlie_work/workflow.py": 25442, "src/charlie_work/reconcile.py": 2952}
    one_regressed = {"src/charlie_work/workflow.py": 25443, "src/charlie_work/reconcile.py": 2952}

    assert _file_size_violations(one_regressed, baseline, FILE_SIZE_CAP) == [
        ("src/charlie_work/workflow.py", 25442, 25443)
    ]


def test_brand_new_over_cap_file_with_no_baseline_fails_closed() -> None:
    baseline: dict[str, int] = {}
    actual = {"src/charlie_work/brand_new_module.py": 900}

    assert _file_size_violations(actual, baseline, FILE_SIZE_CAP) == [
        ("src/charlie_work/brand_new_module.py", 0, 900)
    ]


def test_under_cap_file_not_in_covered_set() -> None:
    baseline = {"src/charlie_work/workflow.py": 25442}
    actual = {"src/charlie_work/small_module.py": 500}

    assert _file_size_violations(actual, baseline, FILE_SIZE_CAP) == []


def test_synthetic_plus_one_line_to_at_mark_file_trips_check() -> None:
    at_mark = 1000
    baseline = {"src/charlie_work/at_mark_file.py": at_mark}

    assert (
        _file_size_violations(
            {"src/charlie_work/at_mark_file.py": at_mark}, baseline, FILE_SIZE_CAP
        )
        == []
    )
    assert _file_size_violations(
        {"src/charlie_work/at_mark_file.py": at_mark + 1}, baseline, FILE_SIZE_CAP
    ) == [("src/charlie_work/at_mark_file.py", at_mark, at_mark + 1)]
    assert (
        _file_size_violations(
            {"src/charlie_work/at_mark_file.py": at_mark - 1}, baseline, FILE_SIZE_CAP
        )
        == []
    )


def _load_baseline() -> dict[str, int]:
    if not _BASELINE_PATH.is_dir():
        pytest.fail(
            f"file_size_ratchet_baseline/ not found at {_BASELINE_PATH}. "
            "Run `python scripts/refresh_file_size_ratchet.py --init` to create it."
        )
    try:
        return load_count_baseline(_BASELINE_PATH)
    except BaselineFormatError as exc:
        pytest.fail(f"file_size_ratchet_baseline/ is malformed (fail closed): {exc}")


def test_baseline_includes_the_two_named_monoliths() -> None:
    baseline = _load_baseline()
    assert "src/charlie_work/workflow.py" in baseline, (
        "workflow.py (the monolith issue #1442 is about) is missing from the "
        "baseline -- the derivation is broken or the file was hand-pruned"
    )
    assert "tests/test_charlie_work.py" not in baseline, (
        "test_charlie_work.py was fully split and deleted by #1554 -- a "
        "lingering baseline mark means refresh_file_size_ratchet.py was not "
        "run in this PR"
    )


def test_baseline_marks_are_at_or_above_the_live_tree() -> None:
    baseline = _load_baseline()
    live = _tracked_py_line_counts(_REPO_ROOT)
    stale_low = [
        (path, mark, live.get(path, 0))
        for path, mark in baseline.items()
        if live.get(path, 0) > mark
    ]
    assert not stale_low, (
        "file_size_ratchet_baseline/ has mark(s) BELOW the live line count "
        "-- a stale-low baseline that false-trips the ratchet. Either the file "
        "grew past its mark (the keystone reports that separately) or the mark "
        "was lowered without the file shrinking; re-run "
        "`python scripts/refresh_file_size_ratchet.py` from a clean tree and "
        "raise any still-low mark to the next multiple of 200 (MARK_QUANTUM):\n"
        + "\n".join(f"  {p}: mark={m}, live={n}" for p, m, n in stale_low)
    )


def test_over_cap_files_do_not_exceed_high_water_mark() -> None:
    baseline = _load_baseline()
    live = _tracked_py_line_counts(_REPO_ROOT)
    violations = _file_size_violations(live, baseline, FILE_SIZE_CAP)

    if violations:
        lines = "\n".join(
            f"  {path}: mark={mark}, now={actual} (+{actual - mark})"
            for path, mark, actual in violations
        )
        pytest.fail(
            "file-size high-water-mark ratchet violated (issue #1442): the "
            "following over-cap file(s) grew past their recorded mark, which "
            "the ratchet never allows:\n"
            f"{lines}\n\n"
            f"{_EXTRACTION_REMEDY}"
        )


def test_keystone_never_writes_the_baseline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = sys.modules[__name__]

    baseline_dir = tmp_path / "file_size_ratchet_baseline"
    entry = baseline_dir / "src" / "charlie_work" / "big.py.count"
    entry.parent.mkdir(parents=True)
    original = "1000\n"
    entry.write_text(original, encoding="utf-8")

    monkeypatch.setattr(mod, "_BASELINE_PATH", baseline_dir)
    monkeypatch.setattr(
        mod,
        "_tracked_py_line_counts",
        lambda repo_root: {"src/charlie_work/big.py": 900},
    )

    mod.test_over_cap_files_do_not_exceed_high_water_mark()

    assert entry.read_text(encoding="utf-8") == original, (
        "the keystone wrote the baseline on shrink -- the test suite must be a "
        "pure assertion; only scripts/refresh_file_size_ratchet.py writes"
    )
    leftovers = [p for p in baseline_dir.rglob("*") if p.is_file() and p != entry]
    assert not leftovers, f"keystone left stray file(s) behind: {leftovers}"


def test_synthetic_plus_one_to_real_workflow_py_trips_check() -> None:
    baseline = _load_baseline()
    path = "src/charlie_work/workflow.py"
    assert path in baseline, "workflow.py must be in the baseline (AC1)"
    live = _tracked_py_line_counts(_REPO_ROOT).get(path, 0)
    mark = baseline[path]

    assert _file_size_violations({path: live}, {path: mark}, FILE_SIZE_CAP) == [], (
        f"workflow.py live count {live} exceeds its mark {mark} -- the keystone "
        "should already have caught this; the baseline is stale-low"
    )
    at_mark = max(live, mark)
    assert _file_size_violations({path: at_mark + 1}, {path: mark}, FILE_SIZE_CAP) == [
        (path, mark, at_mark + 1)
    ], "a +1 line past workflow.py's at-mark position did not trip the ratchet"


def test_extraction_remedy_names_refresh_script() -> None:
    assert "refresh_file_size_ratchet.py" in _EXTRACTION_REMEDY, (
        "the extraction remedy text must name scripts/refresh_file_size_ratchet.py "
        "so a worker fixing a growth violation tightens the baseline in the same PR"
    )
    assert "file_size_ratchet_baseline" in _EXTRACTION_REMEDY
    assert "lower-only" in _EXTRACTION_REMEDY, (
        "the safety rationale (lower-only, never raises) must travel with the "
        "instruction so it is not stripped as a risky mid-PR side effect"
    )


def test_workflow_py_baseline_mark_is_tight_after_shrink() -> None:
    baseline = _load_baseline()
    path = "src/charlie_work/workflow.py"
    assert path in baseline, "workflow.py must be in the baseline (AC1)"
    live = _tracked_py_line_counts(_REPO_ROOT)[path]
    expected_mark = -(-live // MARK_QUANTUM) * MARK_QUANTUM
    assert baseline[path] == expected_mark, (
        f"workflow.py's baseline mark ({baseline[path]}) is not tight against "
        f"the live line count ({live}); the quantized mark should be "
        f"{expected_mark}. A cross-bucket shrink must run "
        f"`python scripts/refresh_file_size_ratchet.py` and commit the lowered "
        f"mark in the same PR (review on PR #1643; design doc Section 3.2 "
        f"'Effect on workflow.py's own size')."
    )


def test_baseline_is_a_fixed_point_of_the_lower_only_refresh() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(_REPO_ROOT / "scripts" / "refresh_file_size_ratchet.py"),
            "--check",
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, (
        "file_size_ratchet_baseline/ is not a fixed point of the lower-only "
        "refresh (issue #1675): an over-cap file shrank or was deleted without "
        "its mark being lowered/dropped in the same PR. Run "
        "`python scripts/refresh_file_size_ratchet.py` and commit the updated "
        "baseline in this PR. Pending changes:\n"
        f"{proc.stdout}{proc.stderr}"
    )
