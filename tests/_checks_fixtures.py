from __future__ import annotations


REQUIRED = ("Tests passed", "Lint & Format")


def _link(run_id: int, job_id: int) -> str:
    return f"https://github.com/owner/repo/actions/runs/{run_id}/job/{job_id}"
