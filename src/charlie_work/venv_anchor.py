from __future__ import annotations

import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .worktree import _resolve_pth_line, _site_packages_dir

__all__ = ["VenvAnchorResult", "verify_interpreter_anchored_editables"]


@dataclass(frozen=True)
class VenvAnchorResult:
    ok: bool
    detail: str
    abstained: bool = False


def _declared_path_source_roots(repo_root: Path) -> tuple[Path, ...]:
    with (repo_root / "pyproject.toml").open("rb") as handle:
        pyproject = tomllib.load(handle)
    sources = pyproject.get("tool", {}).get("uv", {}).get("sources", {})
    roots: list[Path] = []
    for entry in sources.values():
        declared = entry.get("path") if isinstance(entry, dict) else None
        if declared is not None:
            roots.append((repo_root / declared).resolve())
    return tuple(roots)


def verify_interpreter_anchored_editables(
    prefix: Path | None = None,
) -> VenvAnchorResult:
    try:
        if prefix is None:
            if sys.prefix == getattr(sys, "base_prefix", sys.prefix):
                return VenvAnchorResult(
                    ok=True,
                    detail="not running inside a virtualenv; nothing to anchor against",
                    abstained=True,
                )
            prefix = Path(sys.prefix)
        venv = prefix.resolve()
        repo_root = venv.parent
        if not (repo_root / "pyproject.toml").is_file():
            return VenvAnchorResult(
                ok=True,
                detail=f"no pyproject.toml above venv {venv}; cannot anchor",
                abstained=True,
            )

        site_packages = _site_packages_dir(venv)
        if site_packages is None:
            return VenvAnchorResult(
                ok=True,
                detail=f"could not locate site-packages under {venv}; cannot anchor",
                abstained=True,
            )

        allowed_roots = (repo_root, *_declared_path_source_roots(repo_root))

        violations: list[str] = []
        for pth in sorted(site_packages.glob("*.pth")):
            for raw_line in pth.read_text(encoding="utf-8", errors="replace").splitlines():
                target = _resolve_pth_line(site_packages, raw_line)
                if target == Path():
                    continue
                if any(target == root or target.is_relative_to(root) for root in allowed_roots):
                    continue
                violations.append(f"{pth.name} -> {target}")
        if violations:
            expected = ", ".join(str(root) for root in allowed_roots)
            return VenvAnchorResult(
                ok=False,
                detail=(
                    "editable .pth targets escape the interpreter's checkout: "
                    + "; ".join(violations)
                    + f" (allowed: {expected}). The venv at {venv} has been repointed "
                    "by an install run outside this checkout -- re-run "
                    "`uv sync --all-extras` from the checkout root before starting."
                ),
            )
        return VenvAnchorResult(
            ok=True,
            detail=f"all editable .pth targets resolve inside {repo_root} and its declared sources",
        )
    except Exception as exc:  # noqa: BLE001 -- guard must report, never crash startup
        return VenvAnchorResult(
            ok=True,
            detail=f"venv anchor check raised {type(exc).__name__}: {exc}",
            abstained=True,
        )
