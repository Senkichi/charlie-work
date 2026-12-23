from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import yaml

_GH_API_PARAM_FLAG = re.compile(r"(?:^|\s)(?:-f|-F|--field|--raw-field|--input)(?:[=\s]|$)")
_GH_API_METHOD_FLAG = re.compile(r"(?:^|\s)(?:--method[=\s]+|-X\s*)([A-Za-z]+)")
_CHECK_RUNS_ENDPOINT = re.compile(r"(?:^|[/\s'\"])check-runs(?:[/?\s'\"]|$)")
_LINE_CONTINUATION = re.compile(r"\\\r?\n")


@dataclass(frozen=True)
class DynamicCheckSources:
    posting_steps: tuple[str, ...] = ()
    expression_job_names: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.posting_steps or self.expression_job_names)

    def describe(self) -> str:
        parts: list[str] = []
        if self.posting_steps:
            parts.append(
                "a step POSTs to the check-runs API in "
                + ", ".join(self.posting_steps)
                + " (the context may be posted by the workflow itself)"
            )
        if self.expression_job_names:
            parts.append(
                "a job name is a `${{ ... }}` expression in "
                + ", ".join(self.expression_job_names)
                + " (the real name only exists at run time)"
            )
        return "; ".join(parts)


def is_expression_name(name: Any) -> bool:
    return isinstance(name, str) and "${{" in name


def is_check_run_post(run_text: str) -> bool:
    for command in _LINE_CONTINUATION.sub(" ", run_text).splitlines():
        if "gh api" not in command or not _CHECK_RUNS_ENDPOINT.search(command):
            continue
        method = _GH_API_METHOD_FLAG.search(command)
        if method is not None:
            if method.group(1).upper() == "POST":
                return True
        elif _GH_API_PARAM_FLAG.search(command):
            return True
    return False


def _iter_workflow_jobs(repo_root: Path) -> Iterator[tuple[str, str, dict[str, Any]]]:
    workflows_dir = repo_root / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return
    for candidate in sorted(workflows_dir.glob("*.y*ml")):
        try:
            raw = yaml.safe_load(candidate.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            continue
        jobs = raw.get("jobs") if isinstance(raw, dict) else None
        if not isinstance(jobs, dict):
            continue
        for job_id, job in jobs.items():
            if isinstance(job, dict):
                yield candidate.name, str(job_id), job


def _job_posts_check_run(job: dict[str, Any]) -> bool:
    steps = job.get("steps")
    if not isinstance(steps, list):
        return False
    return any(
        isinstance(step, dict)
        and isinstance(step.get("run"), str)
        and is_check_run_post(step["run"])
        for step in steps
    )


def scan_dynamic_check_sources(repo_root: Path) -> DynamicCheckSources:
    posting: list[str] = []
    expression: list[str] = []
    for file_name, job_id, job in _iter_workflow_jobs(repo_root):
        locator = f"{file_name}: job `{job_id}`"
        if _job_posts_check_run(job):
            posting.append(locator)
        if is_expression_name(job.get("name")):
            expression.append(locator)
    return DynamicCheckSources(
        posting_steps=tuple(posting), expression_job_names=tuple(expression)
    )
