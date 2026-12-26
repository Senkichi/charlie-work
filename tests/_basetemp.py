from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest


def shorten_windows_basetemp(config: pytest.Config) -> Path | None:
    if os.name != "nt" or config.option.basetemp is not None:
        return None
    anchor = Path(tempfile.gettempdir()).anchor
    if anchor:
        try:
            base = Path(tempfile.mkdtemp(prefix="pt", dir=anchor))
            config.option.basetemp = str(base)
            return base
        except OSError:
            pass
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "Temp"
    base = Path(tempfile.mkdtemp(prefix="t", dir=root if root.is_dir() else None))
    config.option.basetemp = str(base)
    return base
