from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .config import ConfigError
from .private_slug_gate import count_slug_mentions_in_text, find_slug_mentions_in_diff
from .ratchet_baseline import (
    BaselineFormatError,
    count_delta_in_diff,
    load_count_baseline,
    load_set_baseline,
    write_count_baseline,
    write_set_baseline,
)
from .command_result import CommandResult

PRIVATE_SLUG_BASELINE_DIRNAME = ".private-slug-baseline"
_SLUGS_DIRNAME = "slugs"
_FILES_DIRNAME = "files"


def register_private_slug_check_subparser(subparsers: argparse._SubParsersAction) -> None:
    private_slug_check = subparsers.add_parser(
        "private-slug-check",
        help=(
            "CI gate (issue #1502): fail if the diff adds net-new mentions "
            "of configured private sibling-repo slugs in tracked files. "
            "Ratchet-style against .private-slug-baseline/: a PR that "
            "adds net-new mentions must raise the matching files/*.count "
            "entries by at least the net-new count (tamper-evident in diff "
            "review). Moves (remove + add) produce zero net-new and do not "
            "trigger the gate."
        ),
    )
    private_slug_check.add_argument(
        "--base",
        default="origin/main",
        help="Git ref to diff against (default: origin/main). Uses the "
        "two-dot diff (base..HEAD), same as mojibake-check, for the same "
        "shallow-clone reason.",
    )
    private_slug_check.add_argument(
        "--regenerate",
        action="store_true",
        help="Instead of checking, scan the working tree and rewrite "
        ".private-slug-baseline/files/ with current per-file mention counts. "
        "The slug list is read from the existing baseline directory's slugs/ "
        "entries (or from --slugs when the directory does not exist yet). Run "
        "this after removing mentions to tighten the ratchet, or after "
        "intentionally adding mentions to update the baseline.",
    )
    private_slug_check.add_argument(
        "--slugs",
        default=None,
        help="Comma-separated slug list for --regenerate when the baseline "
        "directory does not exist yet (e.g. --slugs slug-one,slug-two). Ignored "
        "in check mode (slugs come from the baseline directory).",
    )


def _load_slugs(baseline_dir: Path) -> list[str]:
    slugs_dir = baseline_dir / _SLUGS_DIRNAME
    try:
        return sorted(load_set_baseline(slugs_dir))
    except BaselineFormatError as exc:
        raise ConfigError(f"private-slug-check: {exc}") from exc


def _load_head_counts(baseline_dir: Path) -> dict[str, int]:
    files_dir = baseline_dir / _FILES_DIRNAME
    if not files_dir.is_dir():
        return {}
    try:
        return load_count_baseline(files_dir)
    except BaselineFormatError as exc:
        raise ConfigError(f"private-slug-check: {exc}") from exc


def _regenerate_private_slug_baseline(
    repo_root: Path, slugs: list[str], baseline_dir: Path
) -> CommandResult:
    from . import cli

    ls_result = cli.run_captured(
        ["git", "ls-files"],
        cwd=repo_root,
        timeout_seconds=30,
    )
    if not ls_result.ok:
        return CommandResult(
            False,
            f"private-slug-check: could not list tracked files: "
            f"{ls_result.error or ls_result.stderr or 'git ls-files failed'}",
            {"slugs": slugs},
        )

    baseline_prefix = PRIVATE_SLUG_BASELINE_DIRNAME + "/"
    tracked_files = [
        f
        for f in ls_result.stdout.splitlines()
        if f and not f.startswith(baseline_prefix) and f != ".private-slug-baseline.json"
    ]

    files: dict[str, int] = {}
    total = 0
    for rel_path in tracked_files:
        abs_path = repo_root / rel_path
        try:
            text = abs_path.read_text(encoding="utf-8", errors="surrogateescape")
        except (OSError, UnicodeDecodeError):
            continue
        count = count_slug_mentions_in_text(text, slugs)
        if count > 0:
            files[rel_path] = count
            total += count

    write_count_baseline(baseline_dir / _FILES_DIRNAME, files)
    write_set_baseline(baseline_dir / _SLUGS_DIRNAME, slugs)

    return CommandResult(
        True,
        f"private-slug-check: regenerated baseline ({total} mentions across "
        f"{len(files)} file(s), slugs={slugs})",
        {"slugs": slugs, "total": total, "files": files},
    )


def run_private_slug_check_command(args: argparse.Namespace) -> CommandResult:
    from . import cli

    ctx = cli.bootstrap_command(args, redirect_to_main_worktree=False)
    baseline_dir = ctx.repo_root / PRIVATE_SLUG_BASELINE_DIRNAME

    if getattr(args, "regenerate", False):
        if baseline_dir.is_dir():
            slugs = _load_slugs(baseline_dir)
        else:
            raw = getattr(args, "slugs", None)
            if not raw:
                return CommandResult(
                    False,
                    "private-slug-check: --regenerate requires --slugs when "
                    "the baseline directory does not exist yet.",
                    {},
                )
            slugs = [s.strip() for s in raw.split(",") if s.strip()]
        return _regenerate_private_slug_baseline(ctx.repo_root, slugs, baseline_dir)

    if not baseline_dir.is_dir():
        raise ConfigError(
            f"private-slug-check: baseline directory not found: {baseline_dir}. "
            f"Create it with 'charlie private-slug-check --regenerate --slugs <list>'."
        )
    slugs = _load_slugs(baseline_dir)
    if not slugs:
        return CommandResult(
            False,
            "private-slug-check: baseline directory has an empty slugs/ set -- "
            "nothing to check. Populate it or remove the gate.",
            {"slugs": slugs},
        )

    head_counts = _load_head_counts(baseline_dir)
    head_total = sum(head_counts.values())
    base = getattr(args, "base", "origin/main")

    diff_result = cli.run_captured(
        ["git", "diff", f"{base}..HEAD"],
        cwd=ctx.repo_root,
        timeout_seconds=60,
    )
    if not diff_result.ok:
        return CommandResult(
            False,
            f"private-slug-check: could not run git diff against {base}: "
            f"{diff_result.error or diff_result.stderr or 'git diff failed'}",
            {"base": base},
        )

    delta = find_slug_mentions_in_diff(
        diff_result.stdout,
        slugs,
        exclude_paths=frozenset(
            {".private-slug-baseline.json", PRIVATE_SLUG_BASELINE_DIRNAME + "/"}
        ),
    )

    baseline_increase = count_delta_in_diff(
        diff_result.stdout,
        f"{PRIVATE_SLUG_BASELINE_DIRNAME}/{_FILES_DIRNAME}",
    )

    data: dict[str, Any] = {
        "base": base,
        "slugs": slugs,
        "added_count": len(delta.added),
        "removed_count": len(delta.removed),
        "net_new": delta.net_new,
        "baseline_total": head_total,
        "baseline_increase": baseline_increase,
        "added_findings": [
            {"path": f.path, "line": f.line_number, "slug": f.slug, "content": f.content}
            for f in delta.added
        ],
    }

    if delta.net_new > 0 and baseline_increase < delta.net_new:
        lines = [f"  {f.path}:{f.line_number}: mentions '{f.slug}'" for f in delta.added]
        message = (
            f"private-slug-check: {delta.net_new} net-new private-slug mention(s) "
            f"in diff against {base}\n"
            + "\n".join(lines)
            + f"\nBaseline entries increased by {baseline_increase} but "
            f"{delta.net_new} net-new mention(s) were added. Raise the matching "
            f"{PRIVATE_SLUG_BASELINE_DIRNAME}/{_FILES_DIRNAME}/<path>.count "
            f"entries (or add new ones) to acknowledge the new mentions, "
            f"or remove the mentions. The baseline bump is tamper-evident in "
            f"diff review."
        )
        return CommandResult(False, message, data)

    return CommandResult(
        True,
        f"private-slug-check: clean ({delta.net_new} net-new, "
        f"{len(delta.added)} added, {len(delta.removed)} removed; "
        f"baseline {head_total})",
        data,
    )
