from __future__ import annotations

from pathlib import Path

from _worktree_fixtures import _init_repo
from _worktree_shared_fixtures import _create_shared_venv
from charlie_work.worktree import verify_shared_venv


def test_verify_shared_venv_catches_pth_pointing_outside_main_checkout(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    (repo_root / "src" / "charlie_work").mkdir(parents=True)
    (repo_root / "src" / "charlie_work" / "__init__.py").write_text("", encoding="utf-8")
    worktree = tmp_path / "stolen-worktree"
    worktree.mkdir()
    _create_shared_venv(repo_root, pth_target=worktree / "src")

    ok, message = verify_shared_venv(repo_root, repo_root / "shared-venv")

    assert not ok
    assert "_editable_impl_charlie_work.pth" in message
    assert "expected its package root" in message
    assert "uv sync --all-extras" in message


def test_verify_shared_venv_approves_pth_pointing_at_main_checkout(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    (repo_root / "src" / "charlie_work").mkdir(parents=True)
    (repo_root / "src" / "charlie_work" / "__init__.py").write_text("", encoding="utf-8")
    _create_shared_venv(repo_root, pth_target=repo_root / "src")

    ok, message = verify_shared_venv(repo_root, repo_root / "shared-venv")

    assert ok
    assert "configured checkouts" in message


def _setup_repo_with_peer_dep(tmp_path: Path) -> tuple[Path, Path]:
    repo_root = tmp_path / "repo"
    _init_repo(repo_root)
    (repo_root / "src" / "charlie_work").mkdir(parents=True)
    (repo_root / "src" / "charlie_work" / "__init__.py").write_text("", encoding="utf-8")
    (repo_root / "pyproject.toml").write_text(
        '[project]\nname = "charlie-work"\nversion = "0.1.0"\n'
        '[tool.uv.sources]\nci-fleet = { path = "../ci_runners", editable = true }\n',
        encoding="utf-8",
    )
    peer_root = tmp_path / "ci_runners"
    peer_src = peer_root / "src"
    (peer_src / "ci_fleet").mkdir(parents=True)
    (peer_src / "ci_fleet" / "__init__.py").write_text("", encoding="utf-8")
    return repo_root, peer_src


def test_verify_shared_venv_detects_poisoned_foreign_editable(tmp_path: Path) -> None:
    repo_root, peer_src = _setup_repo_with_peer_dep(tmp_path)
    scratch = tmp_path / "scratch" / "src"
    scratch.mkdir(parents=True)
    site_packages = repo_root / "shared-venv" / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    (site_packages / "_editable_impl_charlie_work.pth").write_text(
        str((repo_root / "src").resolve()) + "\n", encoding="utf-8"
    )
    (site_packages / "_editable_impl_ci_fleet.pth").write_text(
        str(scratch.resolve()) + "\n", encoding="utf-8"
    )

    ok, message = verify_shared_venv(repo_root, repo_root / "shared-venv")

    assert not ok
    assert "_editable_impl_ci_fleet.pth" in message
    assert "expected its package root" in message


def test_verify_shared_venv_approves_healthy_foreign_editable(tmp_path: Path) -> None:
    repo_root, peer_src = _setup_repo_with_peer_dep(tmp_path)
    site_packages = repo_root / "shared-venv" / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    (site_packages / "_editable_impl_charlie_work.pth").write_text(
        str((repo_root / "src").resolve()) + "\n", encoding="utf-8"
    )
    (site_packages / "_editable_impl_ci_fleet.pth").write_text(
        str(peer_src.resolve()) + "\n", encoding="utf-8"
    )

    ok, message = verify_shared_venv(repo_root, repo_root / "shared-venv")

    assert ok
    assert "configured checkouts" in message


def test_verify_shared_venv_catches_foreign_editable_when_main_is_healthy(
    tmp_path: Path,
) -> None:
    repo_root, peer_src = _setup_repo_with_peer_dep(tmp_path)
    scratch = tmp_path / "scratch" / "src"
    scratch.mkdir(parents=True)
    site_packages = repo_root / "shared-venv" / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    (site_packages / "_editable_impl_charlie_work.pth").write_text(
        str((repo_root / "src").resolve()) + "\n", encoding="utf-8"
    )
    (site_packages / "_editable_impl_ci_fleet.pth").write_text(
        str(scratch.resolve()) + "\n", encoding="utf-8"
    )

    ok, message = verify_shared_venv(repo_root, repo_root / "shared-venv")

    assert not ok
    assert "_editable_impl_ci_fleet.pth" in message


def test_verify_shared_venv_ignores_non_path_pth_lines(tmp_path: Path) -> None:
    repo_root, _peer_src = _setup_repo_with_peer_dep(tmp_path)
    site_packages = repo_root / "shared-venv" / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    (site_packages / "_editable_impl_charlie_work.pth").write_text(
        str((repo_root / "src").resolve()) + "\n", encoding="utf-8"
    )
    (site_packages / "ci_fleet_probe.pth").write_text(
        "import sys; exec(__import__('importlib').import_module('ci_fleet_probe')._probe())\n",
        encoding="utf-8",
    )
    (site_packages / "_virtualenv.pth").write_text("import _virtualenv\n", encoding="utf-8")

    ok, message = verify_shared_venv(repo_root, repo_root / "shared-venv")

    assert ok
    assert "configured checkouts" in message


def test_verify_shared_venv_catches_foreign_editable_repointed_at_wrong_root(
    tmp_path: Path,
) -> None:
    repo_root, peer_src = _setup_repo_with_peer_dep(tmp_path)
    site_packages = repo_root / "shared-venv" / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    (site_packages / "_editable_impl_charlie_work.pth").write_text(
        str((repo_root / "src").resolve()) + "\n", encoding="utf-8"
    )
    (site_packages / "_editable_impl_ci_fleet.pth").write_text(
        str((repo_root / "src").resolve()) + "\n", encoding="utf-8"
    )

    ok, message = verify_shared_venv(repo_root, repo_root / "shared-venv")

    assert not ok
    assert "_editable_impl_ci_fleet.pth" in message
    assert "expected its package root" in message
    assert str(peer_src.resolve()) in message


def test_verify_shared_venv_unknown_package_falls_back_to_any_root(
    tmp_path: Path,
) -> None:
    repo_root, _peer_src = _setup_repo_with_peer_dep(tmp_path)
    scratch = tmp_path / "scratch" / "src"
    scratch.mkdir(parents=True)
    site_packages = repo_root / "shared-venv" / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    (site_packages / "_editable_impl_charlie_work.pth").write_text(
        str((repo_root / "src").resolve()) + "\n", encoding="utf-8"
    )
    (site_packages / "_editable_impl_mystery_pkg.pth").write_text(
        str(scratch.resolve()) + "\n", encoding="utf-8"
    )

    ok, message = verify_shared_venv(repo_root, repo_root / "shared-venv")

    assert not ok
    assert "_editable_impl_mystery_pkg.pth" in message
    assert "points outside all configured checkouts" in message
