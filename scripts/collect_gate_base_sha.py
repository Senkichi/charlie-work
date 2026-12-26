from __future__ import annotations

import subprocess
import sys


class NotAMergeCommitError(RuntimeError): ...


def merge_base_parent(repo: str = ".", rev: str = "HEAD") -> str:
    proc = subprocess.run(
        ["git", "-C", repo, "rev-list", "--parents", "-n", "1", rev],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise NotAMergeCommitError(f"git rev-list failed for {rev}: {proc.stderr.strip()}")
    fields = proc.stdout.split()
    parents = fields[1:]
    if len(parents) != 2:
        raise NotAMergeCommitError(
            f"{rev} has {len(parents)} parent(s), expected exactly 2: it is not the "
            "pull_request merge ref (refs/pull/N/merge). Refusing to compare "
            "inconsistent snapshots. Is the checkout shallow (needs fetch-depth: 2)?"
        )
    return parents[0]


def main(argv: list[str]) -> int:
    try:
        print(merge_base_parent(argv[1] if len(argv) > 1 else "."))
    except NotAMergeCommitError as exc:
        print(f"collect_gate_base_sha: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
