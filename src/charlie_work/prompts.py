from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from string import Template

TEMPLATE_DIR = Path(__file__).with_name("prompts")

NO_MERGE_CONTRACT_MARKERS: tuple[str, ...] = (
    "## No-merge contract",
    "Your deliverable ENDS at pushing the branch and opening the PR",
)

LOCAL_NO_MERGE_CONTRACT_MARKERS: tuple[str, ...] = (
    "## No-merge contract",
    "Your deliverable ENDS at committing to your branch",
)

NO_MERGE_CONTRACT_VARIANTS: tuple[tuple[str, ...], ...] = (
    NO_MERGE_CONTRACT_MARKERS,
    LOCAL_NO_MERGE_CONTRACT_MARKERS,
)


class MissingNoMergeContractError(RuntimeError):
    def __init__(self, context: str, missing: tuple[str, ...]) -> None:
        self.context = context
        self.missing = missing
        super().__init__(
            f"{context} is missing the no-merge contract (issue #714): "
            f"required marker(s) not found: {', '.join(missing)}. "
            f"A repo-local flat override may have dropped the "
            f"$section_no_merge_contract reference."
        )


def assert_no_merge_contract(prompt: str, *, context: str = "worker prompt") -> None:
    if any(all(m in prompt for m in variant) for variant in NO_MERGE_CONTRACT_VARIANTS):
        return
    missing = tuple(m for m in NO_MERGE_CONTRACT_MARKERS if m not in prompt)
    raise MissingNoMergeContractError(context, missing)


CONVENTIONAL_TITLE_MARKERS: tuple[str, ...] = ("Conventional-Commits format",)


class MissingConventionalTitleError(RuntimeError):
    def __init__(self, context: str, missing: tuple[str, ...]) -> None:
        self.context = context
        self.missing = missing
        super().__init__(
            f"{context} is missing the conventional-commit title instruction "
            f"(issue #715): required marker(s) not found: {', '.join(missing)}. "
            f"A repo-local flat override may mandate a stale "
            f"non-conventional-commit title format (e.g. 'Fix #N: ...')."
        )


def assert_conventional_commit_title(prompt: str, *, context: str = "worker prompt") -> None:
    missing = tuple(m for m in CONVENTIONAL_TITLE_MARKERS if m not in prompt)
    if missing:
        raise MissingConventionalTitleError(context, missing)


EXECUTION_CONTRACT_MARKERS: tuple[str, ...] = (
    "Execution contract (self-detect from your diff)",
    "run the **FULL suite** locally at the final head before pushing",
)
SELECTION_CONTRACT_MARKERS: tuple[str, ...] = (
    "Execution contract (selection decides scope)",
    "runs the **FULL suite** itself whenever the change needs it",
)


class MissingExecutionContractError(RuntimeError):
    def __init__(self, context: str, missing: tuple[str, ...]) -> None:
        self.context = context
        self.missing = missing
        super().__init__(
            f"{context} is missing the execution contract (issue #717): "
            f"required marker(s) not found: {', '.join(missing)}. "
            f"A repo-local flat override may have dropped the "
            f"$section_execution_contract reference, leaving a blanket "
            f"'never run the full local suite' prohibition with no "
            f"carve-out for contract-changing diffs."
        )


def assert_execution_contract(prompt: str, *, context: str = "worker prompt") -> None:
    missing = tuple(m for m in EXECUTION_CONTRACT_MARKERS if m not in prompt)
    if missing and any(m not in prompt for m in SELECTION_CONTRACT_MARKERS):
        raise MissingExecutionContractError(context, missing)


CONTAINMENT_MARKERS: tuple[str, ...] = (
    "**Containment:**",
    "any path outside the assigned worktree root",
)


class MissingContainmentError(RuntimeError):
    def __init__(self, context: str, missing: tuple[str, ...]) -> None:
        self.context = context
        self.missing = missing
        super().__init__(
            f"{context} is missing the widened containment clause (issue #1010): "
            f"required marker(s) not found: {', '.join(missing)}. "
            f"A repo-local flat override may have dropped the "
            f"$section_scope_contract reference or reverted to the old "
            f"repo-scoped wording."
        )


def assert_containment(prompt: str, *, context: str = "worker prompt") -> None:
    missing = tuple(m for m in CONTAINMENT_MARKERS if m not in prompt)
    if missing:
        raise MissingContainmentError(context, missing)


SESSION_SCRATCH_DIR_MARKERS: tuple[str, ...] = (
    "## Scratch files",
    "$TMPDIR",
    "literal `/tmp",
)


class MissingSessionScratchDirError(RuntimeError):
    def __init__(self, context: str, missing: tuple[str, ...]) -> None:
        self.context = context
        self.missing = missing
        super().__init__(
            f"{context} is missing the scratch-file rule (issue #1780): "
            f"required marker(s) not found: {', '.join(missing)}. "
            f"A repo-local flat override may have dropped the "
            f"$section_session_scratch_dir reference, leaving workers "
            f"free to use a literal /tmp/... path shared across "
            f"concurrent sessions."
        )


def assert_session_scratch_dir(prompt: str, *, context: str = "worker prompt") -> None:
    missing = tuple(m for m in SESSION_SCRATCH_DIR_MARKERS if m not in prompt)
    if missing:
        raise MissingSessionScratchDirError(context, missing)


def assert_worker_prompt_contracts(prompt: str, *, context: str = "worker prompt") -> None:
    assert_no_merge_contract(prompt, context=context)
    assert_conventional_commit_title(prompt, context=context)
    assert_execution_contract(prompt, context=context)
    assert_containment(prompt, context=context)
    assert_session_scratch_dir(prompt, context=context)


def assert_rework_prompt_contracts(prompt: str, *, context: str = "rework prompt") -> None:
    assert_no_merge_contract(prompt, context=context)
    assert_execution_contract(prompt, context=context)
    assert_containment(prompt, context=context)
    assert_session_scratch_dir(prompt, context=context)


class PromptTemplateError(RuntimeError):
    def __init__(self, template_path: Path, missing: Iterable[str]) -> None:
        self.template_path = template_path
        self.missing = tuple(sorted(missing))
        super().__init__(
            f"prompt template {template_path} references placeholder(s) that "
            f"nothing supplies: {', '.join(self.missing)}. The template is out "
            f"of sync with the orchestrator; refusing to render a prompt "
            f"containing literal $placeholder text."
        )


def resolve_template(template_name: str, search_dirs: Sequence[Path] = ()) -> Path:
    for directory in search_dirs:
        candidate = Path(directory) / template_name
        if candidate.is_file():
            return candidate
    return TEMPLATE_DIR / template_name


def _unresolved(template_text: str, available: set[str]) -> set[str]:
    return set(Template(template_text).get_identifiers()) - available


def _missing_placeholders(
    template_text: str, sections: Mapping[str, str], available: set[str]
) -> set[str]:
    template = Template(template_text)
    missing = _unresolved(template_text, available)
    for key in set(template.get_identifiers()) & set(sections):
        missing |= _unresolved(sections[key], available)
    return missing


def unsupplied_placeholders(
    template_name: str,
    supplied_keys: Iterable[str],
    *,
    search_dirs: Sequence[Path] = (),
    variants: Sequence[str] = (),
) -> set[str]:
    from .prompt_sections import section_variables

    template_path = resolve_template(template_name, search_dirs)
    template_text = template_path.read_text(encoding="utf-8")
    sections = section_variables(search_dirs=tuple(search_dirs), variants=tuple(variants))
    available = set(supplied_keys) | set(sections)
    return _missing_placeholders(template_text, sections, available)


def render_prompt(
    template_name: str,
    values: Mapping[str, object],
    *,
    search_dirs: Sequence[Path] = (),
    strict: bool = True,
    variants: Sequence[str] = (),
) -> str:
    from .prompt_sections import section_variables

    template_path = resolve_template(template_name, search_dirs)
    template_text = template_path.read_text(encoding="utf-8")
    template = Template(template_text)
    sections = section_variables(search_dirs=tuple(search_dirs), variants=tuple(variants))
    merged = {**sections, **values}
    safe_values = {key: str(value) for key, value in merged.items()}
    if strict:
        missing = _missing_placeholders(template_text, sections, set(merged))
        if missing:
            raise PromptTemplateError(template_path, missing)
    resolved_sections = {
        key: Template(section_text).safe_substitute(safe_values)
        for key, section_text in sections.items()
    }
    final_values = {**resolved_sections, **values}
    final_safe_values = {key: str(value) for key, value in final_values.items()}
    return template.safe_substitute(final_safe_values)


def prompt_template_digest(template_name: str, search_dirs: Sequence[Path] = ()) -> str:
    from .prompt_sections import section_variables

    template_path = resolve_template(template_name, search_dirs)
    template_text = template_path.read_text(encoding="utf-8")
    template = Template(template_text)
    sections = section_variables(search_dirs=tuple(search_dirs))
    referenced = set(template.get_identifiers()) & set(sections)

    hasher = hashlib.sha256()
    hasher.update(template_name.encode("utf-8"))
    hasher.update(b"\x00")
    hasher.update(template_text.encode("utf-8"))
    for key in sorted(referenced):
        hasher.update(b"\x00")
        hasher.update(key.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(sections[key].encode("utf-8"))
    return hasher.hexdigest()


class PromptOverrideDriftError(RuntimeError):
    def __init__(self, errors: Sequence["PromptTemplateError"]) -> None:
        self.errors = tuple(errors)
        details = "; ".join(str(error) for error in self.errors)
        super().__init__(
            f"prompt template drift detected (issue #713); refusing to start: {details}"
        )
