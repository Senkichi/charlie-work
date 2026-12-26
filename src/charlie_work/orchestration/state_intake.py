from __future__ import annotations

from typing import Any

import charlie_work.host_routing as host_routing
import charlie_work.workflow as _wf
from charlie_work.command_result import CommandResult
from charlie_work import labels as _labels


@_wf._guard_state_lock
def intake(self) -> CommandResult:
    issues = host_routing.local_issues(self.gh.issue_list(self.config.labels.ready), self.config)
    written: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    prose_only_deps_issues: list[int] = []
    prose_only_deps_cleared: list[int] = []
    for issue in issues:
        issue_number = int(issue["number"])
        try:
            full_issue = self.gh.issue_view(issue_number)
        except _wf.GitHubError as exc:
            failed.append({"issue": issue_number, "error": str(exc)})
            continue
        issue_dir = self.paths.issues / f"issue-{issue_number}"
        issue_json = issue_dir / "issue.json"
        if not self.dry_run:
            issue_dir.mkdir(parents=True, exist_ok=True)
            self._write_json(issue_json, full_issue)
        prompt_path = self._write_worker_prompt(full_issue, dry_run=self.dry_run)

        body_text = full_issue.get("body", "")
        prose_deps_hold = _wf.detect_prose_only_dependencies(body_text) and not bool(
            _wf.parse_blockers(body_text)
        )
        holds_prose_deps_label = self.config.labels.prose_only_deps in _wf.label_names(full_issue)

        if prose_deps_hold:
            prose_only_deps_issues.append(issue_number)
            if not holds_prose_deps_label:
                try:
                    self.write_gate.apply_issue_labels(
                        self.gh,
                        self.config.labels,
                        issue_number,
                        add=(self.config.labels.prose_only_deps,),
                        cause="intake_prose_only_deps",
                    )
                except Exception:
                    pass
        elif holds_prose_deps_label:
            prose_only_deps_cleared.append(issue_number)
            try:
                self.write_gate.apply_issue_labels(
                    self.gh,
                    self.config.labels,
                    issue_number,
                    remove=(self.config.labels.prose_only_deps,),
                    cause="intake_prose_only_deps_cleared",
                )
            except Exception:
                pass

        written.append(
            {
                "issue": issue_number,
                "prompt_path": str(prompt_path),
                "title": full_issue.get("title"),
                "url": full_issue.get("url"),
                "labels": sorted(_wf.label_names(full_issue)),
                "updated_at": full_issue.get("updatedAt"),
            }
        )
    blocker_cycle_scan = _wf.detect_open_blocker_cycles(self.gh)
    blocker_cycles = blocker_cycle_scan.cycles
    if not self.dry_run:
        with _wf.state_lock(self.paths.state_file):
            state = _wf.load_state(self.paths.state_file)
            for entry in written:
                issue_number = entry["issue"]
                existing = state["issues"].get(str(issue_number), {})
                ready_is_new_episode = _labels.ready_observed_due(
                    self.paths.state_file, self.config.labels, issue_number, entry["labels"]
                )
                state["issues"][str(issue_number)] = {
                    **existing,
                    "number": issue_number,
                    "title": entry["title"],
                    "url": entry["url"],
                    "labels": entry["labels"],
                    "prompt_path": entry["prompt_path"],
                    "updated_at": entry["updated_at"],
                }
                if ready_is_new_episode:
                    state = self._record_event(
                        state,
                        "ready_observed",
                        {"issue_number": issue_number},
                    )
            for failure in failed:
                state = self._record_event(
                    state,
                    "intake_failed",
                    {"issue_number": failure["issue"], "error": failure["error"]},
                )
            if prose_only_deps_issues:
                state = self._record_event(
                    state,
                    "intake_prose_only_deps",
                    {"issue_numbers": sorted(prose_only_deps_issues)},
                )
            if prose_only_deps_cleared:
                state = self._record_event(
                    state,
                    "intake_prose_only_deps_cleared",
                    {"issue_numbers": sorted(prose_only_deps_cleared)},
                )
            for cycle in blocker_cycles:
                state = self._record_event(
                    state,
                    "blocker_cycle",
                    {"issue_numbers": cycle},
                )
            state = self._record_event(
                state,
                "intake",
                {
                    "issue_count": len(issues),
                    "failed_count": len(failed),
                    "blocker_cycles_reported": len(blocker_cycles),
                    "blocker_cycles_truncated": blocker_cycle_scan.truncated,
                },
            )
            self.write_gate.save_state(state)
    message = "intake complete"
    if self.dry_run:
        message = f"dry-run: would intake {len(written)} issue(s)"
    elif failed:
        message = f"intake completed with {len(failed)} failure(s)"
    if prose_only_deps_issues:
        message += f", {len(prose_only_deps_issues)} issue(s) labeled with prose-only dependencies"
    if prose_only_deps_cleared:
        message += (
            f", {len(prose_only_deps_cleared)} issue(s) cleared of the "
            "prose-only-dependencies hold"
        )
    return CommandResult(
        not failed,
        message,
        {
            "issues": written,
            "failed": failed,
            "prose_only_deps_issues": prose_only_deps_issues,
            "prose_only_deps_cleared_issues": prose_only_deps_cleared,
            "blocker_cycles": blocker_cycles,
            "blocker_cycles_truncated": blocker_cycle_scan.truncated,
        },
    )
