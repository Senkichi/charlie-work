from __future__ import annotations

from pathlib import Path

import pytest

from charlie_work.cross_repo_gate import cross_repo_gate

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "cross_repo_gate_swole"


def _load_body(issue_number: int) -> str:
    path = FIXTURES_DIR / f"swole_issue_{issue_number}_body.txt"
    return path.read_text(encoding="utf-8")


@pytest.fixture
def fake_fleet(tmp_path: Path) -> dict[str, Path]:
    roots = {}
    for name in ("swole", "charlie-work", "job-cannon", "fresh-eyes"):
        root = tmp_path / name
        root.mkdir()
        roots[name] = root
    return roots


@pytest.mark.parametrize("issue_number", [92, 94, 213, 218, 276])
def test_real_swole_issue_body_does_not_false_positive(
    issue_number: int, fake_fleet: dict[str, Path]
) -> None:
    body = _load_body(issue_number)
    swole_root = fake_fleet["swole"]

    result = cross_repo_gate(body, swole_root, fake_fleet, "swole")

    assert result.passed is True
    assert result.found_in_repo is None
