from __future__ import annotations

from pathlib import Path
from typing import Any

import charlie_work.workflow as _wf
from charlie_work.markdown_fence import fenced_block
from charlie_work.prompts import (
    assert_worker_prompt_contracts,
    prompt_template_digest,
)
from charlie_work.prompt_skills import active_prompt_variants
from charlie_work.prompt_test_command import prompt_test_command_values
from charlie_work.selection_wrapper import worker_selection


def _render(
    self, template_name: str, values: dict[str, Any], *, variants: tuple[str, ...] = ()
) -> str:
    return _wf.render_prompt(
        template_name, values, search_dirs=self.prompt_dirs, variants=variants
    )


def _write_worker_prompt(self, issue: dict[str, Any], *, dry_run: bool = False) -> Path:
    issue_number = int(issue["number"])
    issue_dir = self.paths.issues / f"issue-{issue_number}"
    prompt_path = issue_dir / "worker-prompt.md"
    prompt = self._render(
        self.config.dispatch.worker_template,
        {
            "issue_number": issue_number,
            "issue_title": issue.get("title", ""),
            "issue_url": issue.get("url", ""),
            "issue_body": issue.get("body", ""),
            "issue_body_block": fenced_block(str(issue.get("body") or ""), "md"),
            "issue_comments": self._render_issue_comments(issue),
            "branch_name": self._branch_name(issue),
            "module_map": self._build_module_map_value(issue_number),
            "attachment_budget": self._build_attachment_budget_value(issue_number),
            **prompt_test_command_values(
                self.config.dispatch.test_command,
                self.repo_root,
                selection=worker_selection(
                    self.repo_root,
                    self.config.dispatch.base_ref,
                    state_file=self.paths.state_file,
                    payload={"issue_number": issue_number},
                    probe=self.config.dispatch.worker_selection_probe,
                ),
            ),
        },
        variants=active_prompt_variants(
            [e.harness for e in self.config.worker.chain], self.repo_root, self.prompt_dirs
        ),
    )
    assert_worker_prompt_contracts(prompt, context=f"worker prompt for issue #{issue_number}")
    if not dry_run:
        issue_dir.mkdir(parents=True, exist_ok=True)
        prompt_path.write_text(prompt, encoding="utf-8")
    return prompt_path


def _review_template_sha(self) -> str:
    return prompt_template_digest("review.md", search_dirs=self.prompt_dirs)
