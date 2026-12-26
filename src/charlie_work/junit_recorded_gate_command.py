from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import Any

from .junit_recorded_gate import (
    JunitRecordedResult,
    compare_recorded_vs_collected_multi,
    render_gate_report,
)
from .command_result import CommandResult


def register_junit_recorded_check_subparser(
    subparsers: argparse._SubParsersAction,
) -> None:
    parser = subparsers.add_parser(
        "junit-recorded-check",
        help=(
            "CI gate (issue #1621): fail when the junit <testcase> count "
            "differs from the pytest --collect-only count. Under load a "
            "full pytest --junit-xml run can exit 0 with zero failures yet "
            "write a junit file that silently omits a contiguous tail of "
            "tests/; this gate makes that shape a merge failure. Runs as a "
            "step of the required 'Tests' job, so no new required-check "
            "name is introduced."
        ),
    )
    parser.add_argument(
        "--junit",
        required=True,
        action="append",
        help=(
            "Path to a junit XML file written by 'pytest --junit-xml=<file>', "
            "relative to the repo root. Repeat for several files (one per CI "
            "shard); a value containing * ? or [ is a glob. Counts are summed "
            "and a test recorded in two files fails the gate."
        ),
    )
    parser.add_argument(
        "--collect",
        required=True,
        help=(
            "Path to a file containing the stdout of "
            "'pytest --collect-only -q' run against the same tree. The "
            "gate sums the per-file counts (pytest 9.x -q format) or reads "
            "the 'N tests collected' summary line (non-q format)."
        ),
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Write the gate report to this file (in addition to stdout). "
            "When set, also writes to $GITHUB_STEP_SUMMARY if that env var "
            "is set (CI step-summary rendering)."
        ),
    )


def _read_file(path: Path, label: str) -> str:
    from .config import ConfigError

    if not path.exists():
        raise ConfigError(
            f"junit-recorded-check: {label} file not found: {path}. "
            f"Ensure the CI workflow ran the corresponding pytest command "
            f"and wrote the output to this path."
        )
    try:
        return path.read_text(encoding="utf-8", errors="surrogateescape")
    except OSError as exc:
        raise ConfigError(
            f"junit-recorded-check: could not read {label} file {path}: {exc}"
        ) from exc


_GLOB_CHARS = frozenset("*?[")


def _resolve_junit_paths(repo_root: Path, raw: str | list[str]) -> list[Path]:
    from .config import ConfigError

    values = [raw] if isinstance(raw, str) else list(raw)
    paths: list[Path] = []
    for value in values:
        if _GLOB_CHARS & set(value):
            matches = sorted(repo_root.glob(value))
            if not matches:
                raise ConfigError(f"junit-recorded-check: --junit {value!r} matched no files")
            paths.extend(matches)
        else:
            paths.append(repo_root / value)
    return paths


def run_junit_recorded_check_command(
    args: argparse.Namespace,
) -> CommandResult:
    from . import cli

    ctx = cli.bootstrap_command(args)
    raw_junit = getattr(args, "junit")
    collect_path = ctx.repo_root / getattr(args, "collect")

    try:
        junit_paths = _resolve_junit_paths(ctx.repo_root, raw_junit)
        junit_xmls = [_read_file(path, "junit") for path in junit_paths]
    except Exception as exc:
        return CommandResult(
            False,
            f"junit-recorded-check: {exc}",
            {"junit": raw_junit if isinstance(raw_junit, str) else list(raw_junit)},
        )
    try:
        collect_output = _read_file(collect_path, "collect")
    except Exception as exc:
        return CommandResult(
            False,
            f"junit-recorded-check: {exc}",
            {"collect": str(collect_path)},
        )

    result: JunitRecordedResult = compare_recorded_vs_collected_multi(junit_xmls, collect_output)
    report = render_gate_report(result)

    output_path = getattr(args, "output", None)
    if output_path:
        out = ctx.repo_root / output_path
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report + "\n", encoding="utf-8")

    step_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if step_summary:
        try:
            with open(step_summary, "a", encoding="utf-8") as f:
                f.write(report + "\n")
        except OSError:
            pass

    data: dict[str, Any] = {
        "junit": (
            str(junit_paths[0])
            if isinstance(raw_junit, str) or len(junit_paths) == 1
            else [str(p) for p in junit_paths]
        ),
        "collect": str(collect_path),
        "recorded": result.recorded,
        "collected": result.collected,
        "suite_tests_attr": result.suite_tests_attr,
        "findings": [{"kind": f.kind, "detail": f.detail} for f in result.findings],
    }

    if result.ok:
        return CommandResult(
            True,
            f"junit-recorded-check: PASSED ({result.recorded} recorded == "
            f"{result.collected} collected)",
            data,
        )

    finding_lines = [f"  {f.kind}: {f.detail}" for f in result.findings]
    message = (
        f"junit-recorded-check: FAILED ({len(result.findings)} finding(s))\n"
        + "\n".join(finding_lines)
        + f"\nRecorded: {result.recorded}, Collected: {result.collected}, "
        f"suite tests attr sum: {result.suite_tests_attr}.\n"
        f"A junit file that records fewer tests than were collected fails "
        f"the merge even when pytest exits 0 with zero failures -- the "
        f"truncated-tail failure mode of issue #1621."
    )
    return CommandResult(False, message, data)
