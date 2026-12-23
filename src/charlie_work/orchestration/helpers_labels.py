from __future__ import annotations

from charlie_work.command_result import CommandResult
from charlie_work.github import GitHubError
from charlie_work.local_work_park import publishes_pull_requests


def _label_color(self, label: str) -> str:
    labels = self.config.labels
    if label == labels.ready:
        return "0E8A16"
    return "5319E7"


def _label_descriptions(self) -> dict[str, str]:
    labels = self.config.labels
    return {
        labels.ready: "Issue is ready for deterministic agentic automation.",
        labels.queued: "Issue is queued by the orchestrator.",
        labels.in_progress: "A worker is implementing this issue.",
        labels.pr_open: "A worker PR exists for this issue.",
        labels.reviewing: "The orchestrator is adversarially reviewing the worker PR.",
        labels.needs_rework: "The worker PR needs another implementation cycle.",
        labels.done: "Automation completed and the issue was merged or resolved.",
        labels.human_needed: "A human product or security decision is needed.",
        labels.operator_queue: "A mechanical failure exhausted its automated retries; needs operator triage.",
        labels.prose_only_deps: "Issue has prose-only dependencies that need structured blocker declarations.",
        labels.merge_hold: "Approved PR is held out of the merge queue by operator request.",
        labels.cross_repo_override: (
            "Operator override: skip both cross-repo pre-flight gates and dispatch normally."
        ),
    }


def _ensure_labels_core(self) -> CommandResult:
    labels = self.config.labels
    desired = list(labels.all)
    if not publishes_pull_requests(self.gh):
        return CommandResult(
            True,
            "no remote label registry on this backend — nothing to ensure",
            {"labels": desired, "missing": []},
        )
    descriptions = self._label_descriptions()
    for label in desired:
        description = descriptions.get(label, "Orchestrator-managed label.")
        self.gh.label_create(label, self._label_color(label), description)
    try:
        live = {
            str(item.get("name") or "") for item in self.gh.label_list() if isinstance(item, dict)
        }
        missing = [name for name in desired if name not in live]
    except GitHubError as exc:
        return CommandResult(
            False,
            f"labels created but verification failed: {exc}",
            {"labels": desired, "missing": None},
        )
    if missing:
        return CommandResult(
            False,
            f"bootstrap incomplete — {len(missing)} label(s) still missing: {missing}",
            {"labels": desired, "missing": missing},
        )
    return CommandResult(True, "labels ensured", {"labels": desired, "missing": []})


def bootstrap_labels(self) -> CommandResult:
    return self._ensure_labels_core()
