"""``load_foreman`` returns a failure value when the repo's config is not valid YAML.

The foreman package returns failures as values. ``load_foreman`` caught only
``ConfigError`` and ``OSError`` around ``load_layered_config``, which lets a
YAML parse error out unwrapped, so one malformed ``orchestrator.config.yaml``
raised out of the Collect step instead of coming back as ``Result.error``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from _foreman_collect_helpers import FOREMAN_NAME, REPO_KEY, _build_world
from _worktree_fixtures import (
    _wt_scratch as _register_wt_scratch,  # noqa: F401 -- registers the wt_scratch fixture
)
from charlie_work.foreman import collect


@pytest.mark.parametrize(
    "text",
    ["local_issues: [unclosed\n", "dispatch:\n  test_command: 'x\n", "a: b: c\n"],
    ids=["flow-sequence", "unterminated-quote", "nested-mapping"],
)
def test_unparseable_repo_config_is_an_error_value(
    tmp_path: Path, wt_scratch: Path, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    world = _build_world(tmp_path, wt_scratch, monkeypatch)
    (world.repo_root / "orchestrator.config.yaml").write_text(text, encoding="utf-8")

    result = collect.load_foreman(world.fleet_dir, FOREMAN_NAME)

    assert not result.ok
    assert result.error.startswith(f"{REPO_KEY}: config failed to load: ")


def test_valid_repo_config_still_loads(
    tmp_path: Path, wt_scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _build_world(tmp_path, wt_scratch, monkeypatch)
    (world.repo_root / "orchestrator.config.yaml").write_text(
        "dispatch:\n  max_concurrent_sessions: 2\n", encoding="utf-8"
    )

    result = collect.load_foreman(world.fleet_dir, FOREMAN_NAME)

    assert result.ok, result.error
    assert result.value.repo_key == REPO_KEY
