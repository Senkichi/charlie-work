"""Report the merge-autonomy ratio, per repo, over a time window."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

AVIATOR_LOGIN = "app/aviator-app"

DEFAULT_LIMIT = 200
DEFAULT_TIMEOUT_SECONDS = 120
DEFAULT_WINDOW_DAYS = 7


@dataclass(frozen=True)
class AutonomyStats:
    total: int
    autonomous: int
    human_counts: dict[str, int]
    unknown: int

    @property
    def human_total(self) -> int:
        return sum(self.human_counts.values())

    @property
    def ratio(self) -> float | None:
        if self.total == 0:
            return None
        return self.autonomous / self.total


def compute_autonomy_stats(prs: list[dict[str, Any]]) -> AutonomyStats:
    autonomous = 0
    unknown = 0
    human_counts: dict[str, int] = {}

    for pr in prs:
        merged_by = pr.get("mergedBy")
        login = merged_by.get("login") if isinstance(merged_by, dict) else None
        if not login:
            unknown += 1
        elif login == AVIATOR_LOGIN:
            autonomous += 1
        else:
            human_counts[login] = human_counts.get(login, 0) + 1

    return AutonomyStats(
        total=len(prs), autonomous=autonomous, human_counts=human_counts, unknown=unknown
    )


def filter_since(prs: list[dict[str, Any]], since: datetime) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for pr in prs:
        merged_at = pr.get("mergedAt")
        if not merged_at:
            continue
        try:
            merged_dt = datetime.fromisoformat(str(merged_at).replace("Z", "+00:00"))
        except ValueError:
            continue
        if merged_dt.tzinfo is None:
            merged_dt = merged_dt.replace(tzinfo=timezone.utc)
        if merged_dt >= since:
            kept.append(pr)
    return kept


@dataclass(frozen=True)
class RepoReport:
    repo: str
    since: str
    raw_fetched: int
    truncated: bool
    stats: AutonomyStats

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "since": self.since,
            "raw_fetched": self.raw_fetched,
            "truncated": self.truncated,
            "total": self.stats.total,
            "autonomous": self.stats.autonomous,
            "human_total": self.stats.human_total,
            "human_counts": dict(self.stats.human_counts),
            "unknown": self.stats.unknown,
            "ratio": self.stats.ratio,
            "note": None if self.stats.total else "no merges in window - ratio undefined",
        }


def build_repo_report(
    repo: str, since: datetime, raw_prs: list[dict[str, Any]], limit: int
) -> RepoReport:
    truncated = len(raw_prs) >= limit
    windowed = filter_since(raw_prs, since)
    stats = compute_autonomy_stats(windowed)
    return RepoReport(
        repo=repo,
        since=since.isoformat().replace("+00:00", "Z"),
        raw_fetched=len(raw_prs),
        truncated=truncated,
        stats=stats,
    )


def fetch_merged_prs(repo: str, limit: int, timeout: int) -> list[dict[str, Any]]:
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "merged",
                "--limit",
                str(limit),
                "--json",
                "number,mergedAt,mergedBy",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(f"gh pr list timed out after {timeout}s for {repo}") from exc
    except FileNotFoundError as exc:
        raise SystemExit("gh CLI is not installed or not on PATH") from exc

    if proc.returncode != 0:
        raise SystemExit(
            f"gh pr list failed for {repo} ({proc.returncode}): {proc.stderr.strip()}"
        )

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"gh pr list returned unparseable JSON for {repo}: {exc}") from exc

    if not isinstance(data, list):
        raise SystemExit(
            f"gh pr list returned unexpected JSON shape for {repo}: {type(data).__name__}"
        )

    if not data:
        raise SystemExit(
            f"gh returned zero merged PRs for {repo} -- treat as a failed query, not a result"
        )

    return data


def fetch_merged_prs_in_window(
    repo: str, since: datetime, limit: int, timeout: int
) -> list[dict[str, Any]]:
    fetch_merged_prs(repo, limit=1, timeout=timeout)

    since_str = since.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "merged",
                "--search",
                f"merged:>={since_str}",
                "--limit",
                str(limit),
                "--json",
                "number,mergedAt,mergedBy",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(f"gh pr list --search timed out after {timeout}s for {repo}") from exc
    except FileNotFoundError as exc:
        raise SystemExit("gh CLI is not installed or not on PATH") from exc

    if proc.returncode != 0:
        raise SystemExit(
            f"gh pr list --search failed for {repo} ({proc.returncode}): {proc.stderr.strip()}"
        )

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SystemExit(
            f"gh pr list --search returned unparseable JSON for {repo}: {exc}"
        ) from exc

    if not isinstance(data, list):
        raise SystemExit(
            f"gh pr list --search returned unexpected JSON shape for {repo}: {type(data).__name__}"
        )

    return data


def _parse_since(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a valid ISO8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _print_human(reports: list[RepoReport]) -> None:
    for report in reports:
        print(f"=== {report.repo}  (since {report.since}) ===")
        if report.truncated:
            print(
                f"  WARNING: gh returned {report.raw_fetched} PRs, hit the page limit -- "
                "results may be truncated, widen --limit",
                file=sys.stderr,
            )
        stats = report.stats
        if stats.total == 0:
            print("  no merges in window - ratio undefined")
            print()
            continue
        print(f"  total merged PRs in window     : {stats.total}")
        print(f"  autonomous (app/aviator-app)   : {stats.autonomous}")
        print(f"  human-merged                   : {stats.human_total}")
        for login, count in sorted(stats.human_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"      {login:<20} {count}")
        print(f"  unknown (mergedBy null/absent) : {stats.unknown}")
        ratio = stats.ratio
        assert ratio is not None
        print(f"  autonomy ratio: {stats.autonomous}/{stats.total} = {ratio:.3f}")
        print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--repo",
        action="append",
        dest="repos",
        metavar="OWNER/NAME",
        required=True,
        help="repo to report on, as owner/name (repeatable; at least one required)",
    )
    parser.add_argument(
        "--since",
        type=_parse_since,
        default=None,
        help="ISO8601 window start (default: 7 days before now)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable JSON output")
    parser.add_argument(
        "--limit", type=int, default=DEFAULT_LIMIT, help=f"gh page size (default: {DEFAULT_LIMIT})"
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"gh subprocess timeout in seconds (default: {DEFAULT_TIMEOUT_SECONDS})",
    )
    args = parser.parse_args(argv)

    repos = tuple(args.repos)
    since = (
        args.since
        if args.since is not None
        else datetime.now(timezone.utc) - timedelta(days=DEFAULT_WINDOW_DAYS)
    )

    reports: list[RepoReport] = []
    for repo in repos:
        raw = fetch_merged_prs_in_window(repo, since, args.limit, args.timeout)
        reports.append(build_repo_report(repo, since, raw, args.limit))

    if args.json:
        print(json.dumps([r.to_json_dict() for r in reports], indent=2))
    else:
        _print_human(reports)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
