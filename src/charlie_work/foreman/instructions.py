from __future__ import annotations

from pathlib import Path
from string import Template

from ..safe_path import contains
from . import Result
from .paths import instructions_path, shared_dir


class _SharedTemplate(Template):
    idpattern = r"(?a:[_a-z](?:[-_a-z0-9]*[_a-z0-9])?)"


def _shared_partials(fleet_dir: Path) -> dict[str, str]:
    root = shared_dir(fleet_dir)
    if not root.is_dir():
        return {}
    partials: dict[str, str] = {}
    for path in sorted(root.glob("*.md")):
        if not path.is_file() or not contains(root, path):
            continue
        try:
            partials[f"section_{path.stem}"] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
    return partials


def load_instructions(fleet_dir: Path, foreman_root: Path) -> Result[str]:
    try:
        path = instructions_path(foreman_root)
    except ValueError as exc:
        return Result(error=str(exc))
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Result(value="")
    except (OSError, UnicodeDecodeError) as exc:
        return Result(error=f"instructions.md: unreadable: {exc}")
    template = _SharedTemplate(text)
    partials = _shared_partials(fleet_dir)
    missing = sorted(
        key
        for key in template.get_identifiers()
        if key.startswith("section_") and key not in partials
    )
    if missing:
        stem = missing[0][len("section_") :]
        return Result(error=f"instructions.md: shared partial {stem!r} not found")
    return Result(value=template.safe_substitute(partials))
