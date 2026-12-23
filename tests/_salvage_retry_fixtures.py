from __future__ import annotations

import pytest

import _git_templates
from _worktree_fixtures import _init_bare_remote_and_clone


@pytest.fixture(scope="module", autouse=True)
def _warm_ebc_git_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    if not _git_templates.reuse_enabled():
        return None
    with pytest.MonkeyPatch.context() as mp:
        for key, value in _git_templates.GIT_CONFIG_ENV.items():
            mp.setenv(key, value)
        _init_bare_remote_and_clone(tmp_path_factory.mktemp("ebc-template-warmup"))
        if _git_templates._REGISTRY.lookup("ebc") is None:
            return None
        return _git_templates.env_fingerprint()
