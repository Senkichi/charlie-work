from __future__ import annotations

import os
from pathlib import Path

import pytest

import charlie_work
from _source_anchor import (
    SOURCE_ANCHOR_OPT_OUT_VAR,
    enforce_source_anchor,
    source_anchor_violation,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _fake_package(root: Path) -> Path:
    pkg = root / "src" / "charlie_work"
    pkg.mkdir(parents=True)
    init = pkg / "__init__.py"
    init.write_text("", encoding="utf-8")
    return init


def _foreign_package() -> Path:
    return (
        REPO_ROOT.parent / "foreign-checkout-not-created" / "src" / "charlie_work" / "__init__.py"
    )


def _norm(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def test_no_violation_when_package_resolves_inside_root(tmp_path: Path) -> None:
    package_file = _fake_package(tmp_path / "worktree")
    assert source_anchor_violation(tmp_path / "worktree", str(package_file)) is None


def test_violation_when_package_resolves_into_another_checkout(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    foreign = _fake_package(tmp_path / "main")

    violation = source_anchor_violation(worktree, str(foreign))

    assert violation is not None
    assert _norm(foreign) in violation
    assert _norm(worktree) in violation


def test_violation_when_package_file_is_none(tmp_path: Path) -> None:
    violation = source_anchor_violation(tmp_path / "repo", None)

    assert violation is not None
    assert "__file__" in violation


def test_sibling_prefix_is_not_containment(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    foreign = _fake_package(tmp_path / "repo2")

    assert source_anchor_violation(root, str(foreign)) is not None


def test_lexical_escape_resolves_before_compare(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    lexical = root / ".." / "outside" / "charlie_work" / "__init__.py"

    violation = source_anchor_violation(root, str(lexical))

    assert violation is not None
    assert _norm(tmp_path / "outside" / "charlie_work" / "__init__.py") in violation


def test_enforce_no_op_when_package_is_anchored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SOURCE_ANCHOR_OPT_OUT_VAR, raising=False)
    monkeypatch.setattr(
        charlie_work, "__file__", str(REPO_ROOT / "src" / "charlie_work" / "__init__.py")
    )

    enforce_source_anchor(REPO_ROOT)


def test_enforce_aborts_session_when_package_escapes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(SOURCE_ANCHOR_OPT_OUT_VAR, raising=False)
    foreign = _foreign_package()
    monkeypatch.setattr(charlie_work, "__file__", str(foreign))

    with pytest.raises(pytest.UsageError) as excinfo:
        enforce_source_anchor(REPO_ROOT)

    message = str(excinfo.value)
    assert _norm(foreign) in message
    assert _norm(REPO_ROOT) in message
    assert SOURCE_ANCHOR_OPT_OUT_VAR in message


def test_enforce_opt_out_env_var_skips_the_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(charlie_work, "__file__", str(_foreign_package()))
    monkeypatch.setenv(SOURCE_ANCHOR_OPT_OUT_VAR, "1")

    enforce_source_anchor(REPO_ROOT)


def test_enforce_opt_out_empty_value_does_not_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(charlie_work, "__file__", str(_foreign_package()))
    monkeypatch.setenv(SOURCE_ANCHOR_OPT_OUT_VAR, "")

    with pytest.raises(pytest.UsageError):
        enforce_source_anchor(REPO_ROOT)


def test_conftest_defines_sessionstart_hook() -> None:
    import conftest

    assert callable(getattr(conftest, "pytest_sessionstart", None))


def test_conftest_sessionstart_enforces_the_anchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import conftest

    monkeypatch.delenv(SOURCE_ANCHOR_OPT_OUT_VAR, raising=False)
    monkeypatch.setattr(charlie_work, "__file__", str(_foreign_package()))

    with pytest.raises(pytest.UsageError):
        conftest.pytest_sessionstart(None)


@pytest.mark.skipif(
    bool(os.environ.get(SOURCE_ANCHOR_OPT_OUT_VAR)),
    reason=(
        f"{SOURCE_ANCHOR_OPT_OUT_VAR} is set -- this session deliberately "
        "resolves charlie_work outside the checkout, so there is no anchor to assert"
    ),
)
def test_this_session_itself_is_anchored() -> None:
    assert source_anchor_violation(REPO_ROOT, charlie_work.__file__) is None
