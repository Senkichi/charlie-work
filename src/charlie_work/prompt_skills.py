from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from pathlib import Path

from .harnesses import HARNESS_REGISTRY
from .prompt_sections import section_variables

SKILLS_VARIANT = "skills"

DECLARATION_SECTION = "section_available_skills"

_SKILL_BULLET = re.compile(r"^- `/([a-z0-9][a-z0-9-]*)`", re.MULTILINE)


def declared_skills(search_dirs: Sequence[Path] = ()) -> tuple[str, ...]:
    text = section_variables(tuple(search_dirs), variants=(SKILLS_VARIANT,)).get(
        DECLARATION_SECTION, ""
    )
    return tuple(dict.fromkeys(_SKILL_BULLET.findall(text)))


def provisioned_skills(repo_root: Path, skill_dirs: Iterable[str]) -> frozenset[str]:
    names: set[str] = set()
    for skill_dir in skill_dirs:
        for manifest in (repo_root / skill_dir).glob("*/SKILL.md"):
            if manifest.is_file():
                names.add(manifest.parent.name)
    return frozenset(names)


def active_prompt_variants(
    worker_harness: str | Sequence[str],
    repo_root: Path | None,
    search_dirs: Sequence[Path] = (),
) -> tuple[str, ...]:
    harnesses = (worker_harness,) if isinstance(worker_harness, str) else tuple(worker_harness)
    if not harnesses or repo_root is None:
        return ()
    declared = declared_skills(search_dirs)
    if not declared:
        return ()
    for harness in harnesses:
        capabilities = HARNESS_REGISTRY.get(harness)
        if capabilities is None or not capabilities.skill_dirs:
            return ()
        if not set(declared) <= provisioned_skills(repo_root, capabilities.skill_dirs):
            return ()
    return (SKILLS_VARIANT,)
