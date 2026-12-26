from __future__ import annotations

import subprocess
from pathlib import Path

from charlie_work.cross_repo_gate import cross_repo_gate


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


_IN_REPO_PATHS = (
    "src/charlie_work/citation_check.py",
    "src/charlie_work/workflow.py",
    "tests/test_citation_check.py",
    "tests/test_citation_drift_dispatch.py",
)

_FOREIGN_PATHS = (
    "job_finder/web/ats_prober.py",
    "job_finder/web/careers_crawler/_cohort_legitimacy.py",
    "job_finder/db/_assessment_writer.py",
    "job_finder/db/_jobs.py",
    "job_finder/web/scheduler/_jobs.py",
)

_GITIGNORED_PATH = ".var/charlie-work/issues/issue-1933/BLOCKED.md"


def _synthetic_1452_body() -> str:
    return (
        "citation-drift checker: file_missing false alarms for real files "
        "cited by basename; no ambiguity handling.\n\n"
        "None of the files are missing. All flagged paths exist under real "
        "directories:\n"
        f"- `ats_prober.py` -> `{_FOREIGN_PATHS[0]}`\n"
        f"- `_cohort_legitimacy.py` -> `{_FOREIGN_PATHS[1]}`\n"
        f"- `_assessment_writer.py` -> `{_FOREIGN_PATHS[2]}`\n"
        f"- `_jobs.py` -> AMBIGUOUS: `{_FOREIGN_PATHS[3]}` AND `{_FOREIGN_PATHS[4]}`\n\n"
        "## Checker location (this repo)\n\n"
        f"- `{_IN_REPO_PATHS[0]}` -- entry point\n"
        f"- `{_IN_REPO_PATHS[1]}` -- dispatch-time call site\n"
        f"- `{_IN_REPO_PATHS[2]}`, `{_IN_REPO_PATHS[3]}` -- existing tests\n\n"
        f"A jc worker's analysis (jc `{_GITIGNORED_PATH}`) independently "
        "confirmed the fix shape.\n"
    )


def test_1452_current_body_shape_passes_with_job_finder_paths_missing(
    tmp_path: Path,
) -> None:
    _git(tmp_path, "init")
    (tmp_path / ".gitignore").write_text(".var/\n", encoding="utf-8")
    for rel_path in _IN_REPO_PATHS:
        real_path = tmp_path / rel_path
        real_path.parent.mkdir(parents=True, exist_ok=True)
        real_path.write_text("# placeholder\n", encoding="utf-8")

    result = cross_repo_gate(_synthetic_1452_body(), tmp_path)

    assert result.passed is True
    assert set(result.referenced_paths) == set(_IN_REPO_PATHS) | set(_FOREIGN_PATHS)
    assert set(result.missing_paths) == set(_FOREIGN_PATHS)
    assert result.neutral_paths == (_GITIGNORED_PATH,)
    assert result.reason == "at least one referenced path exists in the target repo"
