from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from charlie_work.prompts import TEMPLATE_DIR

WORKER_SECTIONS_DIRNAME = "worker_sections"

PACKAGE_WORKER_SECTIONS_DIR = TEMPLATE_DIR / WORKER_SECTIONS_DIRNAME


def _section_roots(search_dirs: Sequence[Path]) -> tuple[Path, ...]:
    return tuple(Path(directory) / WORKER_SECTIONS_DIRNAME for directory in search_dirs) + (
        PACKAGE_WORKER_SECTIONS_DIR,
    )


def section_variant_names(search_dirs: Sequence[Path] = ()) -> tuple[str, ...]:
    return tuple(
        sorted(
            {
                child.name
                for root in _section_roots(search_dirs)
                if root.is_dir()
                for child in root.iterdir()
                if child.is_dir()
            }
        )
    )


def section_variables(
    search_dirs: tuple[Path, ...] = (), variants: Sequence[str] = ()
) -> dict[str, str]:
    sections: dict[str, str] = {}
    seen_stems: set[str] = set()
    for root in _section_roots(search_dirs):
        for directory in (*(root / variant for variant in variants), root):
            if not directory.is_dir():
                continue
            for candidate in sorted(directory.glob("*.md")):
                stem = candidate.stem
                if stem in seen_stems:
                    continue
                seen_stems.add(stem)
                sections[f"section_{stem}"] = candidate.read_text(encoding="utf-8")
    for variant in section_variant_names(search_dirs):
        for root in _section_roots(search_dirs):
            for candidate in sorted((root / variant).glob("*.md")):
                sections.setdefault(f"section_{candidate.stem}", "")
    return sections
