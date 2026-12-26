from __future__ import annotations

from _helpers import EXAMPLES_DIR

from charlie_work.foreman.charter import ARMING_MODES, load_charter
from charlie_work.foreman.instructions import load_instructions

FOREMEN = EXAMPLES_DIR / "foremen"
MIGRATION = FOREMEN / "migration"
PLACEHOLDER_REPO = "<owner>/<repo>"


def test_migration_charter_loads() -> None:
    result = load_charter(MIGRATION, registered_repos={PLACEHOLDER_REPO})
    assert result.ok, result.error
    charter = result.value
    assert charter.name == "migration"
    assert charter.repos == (PLACEHOLDER_REPO,)
    assert not charter.standing
    assert charter.done_when is not None and charter.done_when.check
    assert charter.arming in ARMING_MODES


def test_shared_partial_resolves_from_migration_instructions() -> None:
    result = load_instructions(EXAMPLES_DIR, MIGRATION)
    assert result.ok, result.error
    rendered = result.value
    for fragment in (
        "wasted worker run",
        "every caller, every test that imports or patches it",
        "A worker never makes a design decision",
        "Read the charter's outcome literally",
        "Never state a number you did not measure",
    ):
        assert fragment in rendered
