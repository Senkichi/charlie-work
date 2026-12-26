from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .command_result import CommandResult
from .config import ConfigError
from .github_body_scan import parse_blockers
from .issue_contract_lint import lint_issue_body


def register_lint_issue_subparser(
    subparsers: argparse._SubParsersAction,
) -> None:
    parser = subparsers.add_parser(
        "lint-issue",
        help=(
            "Lint issue-body files against the dispatchable-body contract "
            "(issue #3115): declared blockers must equal the expected set, no "
            "prose-only dependencies, no path:line citations, no "
            "closing-keyword issue references. Prints one JSON document with "
            "the repo's Ready label and a result per body. Exit 0 when all "
            "pass, 1 when a body fails, 2 when the repo's fleet config cannot "
            "be loaded."
        ),
    )
    parser.add_argument(
        "--body",
        action="append",
        required=True,
        type=Path,
        metavar="FILE",
        help=(
            "Issue-body file to lint; repeat to lint several bodies. The Nth "
            "--body pairs with the Nth --blockers. Relative paths resolve "
            "against the current directory."
        ),
    )
    parser.add_argument(
        "--blockers",
        action="append",
        required=True,
        metavar="CSV",
        help=(
            "Comma-separated issue numbers the paired --body is expected to "
            "declare as blockers; pass '' for none. Repeatable, paired "
            "positionally with --body."
        ),
    )


def _parse_blocker_csv(spec: str) -> frozenset[int]:
    numbers: set[int] = set()
    for piece in spec.split(","):
        piece = piece.strip()
        if not piece:
            continue
        try:
            numbers.add(int(piece))
        except ValueError:
            raise ConfigError(
                f"lint-issue: --blockers value {spec!r} is not a comma-separated "
                f"list of issue numbers (bad item {piece!r})"
            ) from None
    return frozenset(numbers)


def run_lint_issue_command(args: argparse.Namespace) -> CommandResult:
    from . import cli

    bodies: list[Path] = list(args.body)
    blocker_specs: list[str] = list(args.blockers)
    if len(bodies) != len(blocker_specs):
        raise ConfigError(
            f"lint-issue: --body and --blockers must be given in pairs "
            f"({len(bodies)} body file(s), {len(blocker_specs)} blocker spec(s))"
        )
    expected = [_parse_blocker_csv(spec) for spec in blocker_specs]

    ctx = cli.bootstrap_command(args, redirect_to_main_worktree=False)

    results: list[dict[str, Any]] = []
    all_ok = True
    for body_path, expected_set in zip(bodies, expected):
        result: dict[str, Any] = {
            "body": str(body_path),
            "expected_blockers": sorted(expected_set),
        }
        try:
            text = body_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            result["ok"] = False
            result["blockers"] = None
            result["problems"] = [f"cannot read body file: {exc}"]
            all_ok = False
        else:
            problems = lint_issue_body(text, expected_set)
            result["ok"] = not problems
            result["blockers"] = parse_blockers(text)
            result["problems"] = list(problems)
            if problems:
                all_ok = False
        results.append(result)

    failed = sum(1 for r in results if not r["ok"])
    document = {
        "ok": all_ok,
        "ready_label": ctx.config.labels.ready,
        "results": results,
    }
    return CommandResult(
        all_ok,
        f"lint-issue: {len(results)} body file(s), {failed} failed",
        document,
    )
