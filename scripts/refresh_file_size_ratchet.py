"""Maintain the file-size high-water-mark ratchet baseline (issue #1442)."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

_FALLBACK_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_FALLBACK_SRC) not in sys.path:
    sys.path.insert(0, str(_FALLBACK_SRC))

from charlie_work.ratchet_baseline import (  # noqa: E402
    BaselineFormatError,
    load_count_baseline,
    write_count_baseline,
)

FILE_SIZE_CAP = 800

MARK_QUANTUM = 200

_BASELINE_NAME = "file_size_ratchet_baseline"


def _quantize_mark(lines: int) -> int:
    return -(-lines // MARK_QUANTUM) * MARK_QUANTUM


def _repo_root() -> Path:
    script_dir = Path(__file__).resolve().parent
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=script_dir,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            return Path(out.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return script_dir.parent


def _tracked_py_files(repo_root: Path) -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "*.py"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if out.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {out.stderr.strip()}")
    return [repo_root / line for line in out.stdout.splitlines() if line.endswith(".py")]


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _scan_over_cap(repo_root: Path) -> dict[str, int]:
    over: dict[str, int] = {}
    for path in _tracked_py_files(repo_root):
        try:
            lines = _line_count(path)
        except OSError:
            continue
        if lines > FILE_SIZE_CAP:
            over[path.relative_to(repo_root).as_posix()] = lines
    return over


def _load_baseline(path: Path) -> dict[str, int]:
    if not path.is_dir():
        return {}
    return load_count_baseline(path)


def _write_baseline(path: Path, marks: dict[str, int]) -> None:
    write_count_baseline(path, marks)


def _read_baseline_or_report(baseline_path: Path) -> dict[str, int] | None:
    try:
        return _load_baseline(baseline_path)
    except BaselineFormatError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return None


def _init(repo_root: Path, baseline_path: Path, dry_run: bool) -> int:
    existing = _read_baseline_or_report(baseline_path)
    if existing is None:
        return 1
    if existing and not dry_run:
        print(
            f"ERROR: baseline already exists at {baseline_path} with "
            f"{len(existing)} entries. --init is a one-time setup; use the "
            "default (lower-only) mode to maintain it, or delete the "
            "directory first to regenerate from scratch.",
            file=sys.stderr,
        )
        return 1
    marks = {path: _quantize_mark(lines) for path, lines in _scan_over_cap(repo_root).items()}
    if dry_run:
        print(f"[dry-run] would write {len(marks)} entries to {baseline_path}")
        return 0
    _write_baseline(baseline_path, marks)
    print(f"wrote {len(marks)} high-water marks to {baseline_path}")
    return 0


def _lower_plan(
    baseline: dict[str, int], over: dict[str, int]
) -> tuple[dict[str, int], list[str]]:
    updated = dict(baseline)
    changes: list[str] = []
    for path, mark in baseline.items():
        current = over.get(path)
        if current is None:
            del updated[path]
            changes.append(f"  - {path}: dropped (no longer over cap)")
            continue
        target = _quantize_mark(current)
        if target < mark:
            updated[path] = target
            changes.append(f"  ~ {path}: {mark} -> {target} (lowered; live={current})")
        elif current > mark:
            changes.append(
                f"  ! {path}: {mark} -> live={current} (GROWTH -- not raised; CI will "
                f"fail; a reviewed raise must use {target})"
            )
    return updated, changes


def _lower(repo_root: Path, baseline_path: Path, dry_run: bool) -> int:
    baseline = _read_baseline_or_report(baseline_path)
    if baseline is None:
        return 1
    if not baseline:
        print(
            f"ERROR: no baseline at {baseline_path}. Run with --init first to "
            "create it from the live tree.",
            file=sys.stderr,
        )
        return 1
    updated, changes = _lower_plan(baseline, _scan_over_cap(repo_root))
    if not changes:
        print(f"no changes; baseline at {baseline_path} is current")
        return 0
    if dry_run:
        print(f"[dry-run] would apply {len(changes)} change(s):")
        for c in changes:
            print(c)
        return 0
    _write_baseline(baseline_path, updated)
    print(f"applied {len(changes)} change(s) to {baseline_path}:")
    for c in changes:
        print(c)
    return 0


def _check(repo_root: Path, baseline_path: Path) -> int:
    baseline = _read_baseline_or_report(baseline_path)
    if baseline is None:
        return 1
    if not baseline:
        print(
            f"ERROR: no baseline at {baseline_path}. Run with --init first to "
            "create it from the live tree.",
            file=sys.stderr,
        )
        return 1
    updated, changes = _lower_plan(baseline, _scan_over_cap(repo_root))
    if updated == baseline:
        print(f"no pending lowerings; baseline at {baseline_path} is a fixed point")
        for c in changes:
            print(c)
        return 0
    print(
        f"baseline at {baseline_path} is not a fixed point of the lower-only "
        "refresh; run `python scripts/refresh_file_size_ratchet.py` and commit "
        "the updated file_size_ratchet_baseline/ entries in the same PR to apply:"
    )
    for c in changes:
        print(c)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--init", action="store_true", help="one-time baseline generation")
    mode.add_argument(
        "--check",
        action="store_true",
        help=(
            "fixed-point gate: exit non-zero (listing pending changes) when the "
            "checked-in baseline is not already a fixed point of the lower-only "
            "refresh; writes nothing (issue #1675)"
        ),
    )
    parser.add_argument("--dry-run", action="store_true", help="print changes without writing")
    args = parser.parse_args()

    repo_root = _repo_root()
    baseline_path = repo_root / _BASELINE_NAME
    if args.init:
        return _init(repo_root, baseline_path, args.dry_run)
    if args.check:
        if args.dry_run:
            parser.error("--check never writes; --dry-run is redundant")
        return _check(repo_root, baseline_path)
    return _lower(repo_root, baseline_path, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
