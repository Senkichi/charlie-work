from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

import charlie_work

SOURCE_ANCHOR_OPT_OUT_VAR = "CHARLIE_WORK_TEST_SOURCE_ANCHOR_OPT_OUT"


def _canonical(path: Path) -> Path:
    return Path(os.path.normcase(os.path.realpath(path)))


def source_anchor_violation(repo_root: Path, package_file: str | None) -> str | None:
    root = _canonical(repo_root)
    if package_file is None:
        return (
            "charlie_work source-identity assertion failed (issue #1665): "
            "charlie_work has no __file__ (namespace-package resolution?) -- "
            f"cannot prove the package comes from {root}. "
            f"Export {SOURCE_ANCHOR_OPT_OUT_VAR}=1 to skip this check."
        )
    resolved = _canonical(Path(package_file))
    if resolved.is_relative_to(root):
        return None
    return (
        "charlie_work source-identity assertion failed (issue #1665): "
        f"charlie_work.__file__ resolved to {resolved}, which is outside the "
        f"repository root that owns this conftest.py ({root}). This run would "
        "collect tests from one checkout while executing another's code "
        "(stray editable .pth in user-site, ancestor .venv discovery, or a "
        "bare-python invocation with no project venv). Re-run via "
        "`uv run --extra dev pytest` from the checkout root. If this layout "
        f"is intentional (shared-venv PYTHONPATH shadow), export "
        f"{SOURCE_ANCHOR_OPT_OUT_VAR}=1 to skip this check."
    )


def enforce_source_anchor(repo_root: Path) -> None:
    if os.environ.get(SOURCE_ANCHOR_OPT_OUT_VAR):
        sys.stderr.write(
            f"note: {SOURCE_ANCHOR_OPT_OUT_VAR} is set; skipping the charlie_work "
            "source-identity check (issue #1665)\n"
        )
        return
    violation = source_anchor_violation(repo_root, getattr(charlie_work, "__file__", None))
    if violation is not None:
        raise pytest.UsageError(violation)


__all__ = [
    "SOURCE_ANCHOR_OPT_OUT_VAR",
    "enforce_source_anchor",
    "source_anchor_violation",
]
