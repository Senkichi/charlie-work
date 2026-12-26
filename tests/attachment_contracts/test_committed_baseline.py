from __future__ import annotations

from pathlib import Path

from charlie_work.attachment_contracts import baseline_dir
from charlie_work.attachment_contracts.baseline import (
    BASELINE_DIRNAME,
    BASELINE_FILENAME,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_committed_baseline_directory_loads() -> None:
    document = baseline_dir.load_dir(_REPO_ROOT / BASELINE_DIRNAME)
    assert document["entries"], "committed baseline must carry at least one entry"


def test_committed_baseline_is_directory_not_file() -> None:
    assert (_REPO_ROOT / BASELINE_DIRNAME).is_dir()
    assert not (_REPO_ROOT / BASELINE_FILENAME).exists()
