from __future__ import annotations

import logging
from pathlib import Path

from .atomic_write import write_text_atomic

logger = logging.getLogger(__name__)

_REVIEW_COMMAND_TEMPLATE: tuple[str, ...] = (
    "devin",
    "{model_args}",
    "--prompt-file",
    "{prompt_path}",
    "--print",
    "--respect-workspace-trust",
    "false",
)


_REVIEW_EXEC_ALLOWLIST: tuple[str, ...] = (
    "Exec(gh issue view)",
    "Exec(gh pr view)",
    "Exec(gh pr diff)",
    "Exec(gh pr checks)",
    "Exec(grep)",
    "Exec(cat)",
    "Exec(head)",
    "Exec(tail)",
    "Exec(wc)",
    "Exec(ls)",
    "Exec(pwd)",
)


def _write_review_permissions(checkout_path: Path) -> None:
    try:
        from .devin_shell import _write_json

        _write_json(
            checkout_path / ".devin" / "config.local.json",
            {"permissions": {"allow": list(_REVIEW_EXEC_ALLOWLIST)}},
        )
    except OSError as exc:
        logger.warning(
            "could not write review exec allow-list in %s: %s (reviewer may hit "
            "an exec rejection)",
            checkout_path,
            exc,
        )


REVIEW_EXEC_SECTION_HEADING = "## Shell commands in this review session"


def _review_exec_commands_text() -> str:
    return ", ".join(f"`{entry[len('Exec(') : -1]}`" for entry in _REVIEW_EXEC_ALLOWLIST)


def _review_exec_prompt_section() -> str:
    commands = _review_exec_commands_text()
    return (
        f"{REVIEW_EXEC_SECTION_HEADING}\n\n"
        "This session is headless and read-only. Commands that need approval are "
        "REFUSED, and a refusal can end the session before you emit a verdict -- "
        "the review is then lost.\n\n"
        f"- The ONLY shell commands you may run: {commands}. Run nothing else -- not "
        "other `git` subcommands (not even read-only ones such as `git worktree` or "
        "`git log --stat`), not `sed`, `awk`, `jq`, and not a pipe into any "
        "unlisted program. Unlisted commands are refused unpredictably.\n"
        "- Read files (including this packet's `pr.json`, `diff.patch` and "
        "`interdiff.patch`) with your file-reading and search tools, not the shell. "
        "The packet already contains the PR's diff and metadata.\n"
        "- Do NOT run tests, linters, interpreters, or package managers (`pytest`, "
        "`uv`, `python`, `ruff`, `npm`, ...). CI has already run them: results are "
        "in the CI status section and `checks.json` of this packet. Judge test "
        "adequacy by reading the tests.\n"
    )


def _write_devin_review_prompt(prompt_path: Path) -> Path:
    derived = prompt_path.with_name(f"{prompt_path.stem}.devin{prompt_path.suffix}")
    try:
        text = prompt_path.read_text(encoding="utf-8")
        write_text_atomic(derived, f"{text.rstrip()}\n\n{_review_exec_prompt_section()}")
    except OSError as exc:
        logger.warning(
            "could not write devin review prompt %s: %s (using %s without the exec section)",
            derived,
            exc,
            prompt_path,
        )
        return prompt_path
    return derived


def _sanitize_review_command_template(command_template: tuple[str, ...]) -> tuple[str, ...]:
    filtered: list[str] = []
    skip_next = False
    for token in command_template:
        if skip_next:
            skip_next = False
            continue
        if token == "--permission-mode":
            skip_next = True
            continue
        if token.startswith("--permission-mode="):
            continue
        filtered.append(token)
    return tuple(filtered)
