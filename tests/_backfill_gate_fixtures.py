from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

import _git_templates
from _worktree_fixtures import _init_repo


def _make_repo_with_fix(tmp_path: Path, name: str) -> tuple[Path, str]:
    repo = tmp_path / name
    _init_repo(repo)
    marks_path = tmp_path / f"{name}.marks"
    subprocess.run(
        ["git", "fast-import", "--quiet", f"--export-marks={marks_path}"],
        cwd=repo,
        input=b"""\
commit refs/heads/fix-tip
mark :1
committer Test User <test@example.test> 0 +0000
data <<MSG
the renderer fix
MSG
from refs/heads/main
M 100644 inline fix.txt
data <<EOT
fix
EOT
reset refs/heads/main
from :1
reset refs/heads/fix-tip
from 0000000000000000000000000000000000000000
""",
        check=True,
        capture_output=True,
    )
    fix_sha = marks_path.read_text(encoding="utf-8").split()[1]
    return repo, fix_sha


def _make_repo_without_fix(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    _init_repo(repo)
    return repo


@pytest.fixture(scope="module", name="deployment_gate_repos")
def _deployment_gate_repos(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, str, Path]:
    base = tmp_path_factory.mktemp("deployment-gate-repos")
    with pytest.MonkeyPatch.context() as mp:
        for key, value in _git_templates.GIT_CONFIG_ENV.items():
            mp.setenv(key, value)
        with_fix, fix_sha = _make_repo_with_fix(base, "with-fix")
        without_fix = _make_repo_without_fix(base, "without-fix")
    return with_fix, fix_sha, without_fix
