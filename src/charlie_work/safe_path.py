from __future__ import annotations

from pathlib import Path


def _resolve_defensive(path: Path) -> Path:
    return path.resolve()


def contains(base: Path, candidate: Path) -> bool:
    resolved_base = _resolve_defensive(base)
    resolved_candidate = _resolve_defensive(candidate)
    return resolved_candidate == resolved_base or resolved_candidate.is_relative_to(resolved_base)


def require_contained(base: Path, candidate: Path, *, context: str) -> Path:
    resolved_base = _resolve_defensive(base)
    resolved_candidate = _resolve_defensive(candidate)
    if resolved_candidate != resolved_base and not resolved_candidate.is_relative_to(
        resolved_base
    ):
        raise ValueError(
            f"{context}: {candidate} resolves to {resolved_candidate}, which "
            f"escapes {base} (resolves to {resolved_base})"
        )
    return resolved_candidate


__all__ = ["contains", "require_contained"]
