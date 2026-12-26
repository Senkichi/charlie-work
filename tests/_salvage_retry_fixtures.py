"""Module-scoped git-template warm-up for the salvage-retry suite."""

from __future__ import annotations

import pytest

import _git_templates
from _worktree_fixtures import _init_bare_remote_and_clone


@pytest.fixture(scope="module", autouse=True)
def _warm_ebc_git_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    """Build the bare-remote/clone template at module setup, not in a test row.

    Every real-git arrangement here materializes the ``ebc`` shape. The first
    materialization in an xdist worker otherwise runs the multi-spawn template
    build inside whichever row runs first. Module fixtures run before the
    function-scoped git isolation fixture, so apply its ``GIT_CONFIG_*`` values
    here; otherwise the template is keyed under an environment the call phase
    never looks up.
    """
    if not _git_templates.reuse_enabled():
        return None
    with pytest.MonkeyPatch.context() as mp:
        for key, value in _git_templates.GIT_CONFIG_ENV.items():
            mp.setenv(key, value)
        _init_bare_remote_and_clone(tmp_path_factory.mktemp("ebc-template-warmup"))
        if _git_templates._REGISTRY.lookup("ebc") is None:
            return None
        return _git_templates.env_fingerprint()
