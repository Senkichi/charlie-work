from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest
from _src_ast import parsed, parsed_source

_SRC_DIR = Path(__file__).resolve().parents[2] / "src" / "charlie_work" / "attachment_contracts"
_PKG_DIR = Path(__file__).resolve().parents[2] / "packages" / "attachment-contracts"


def _intra_repo_imports(source: str, filename: str) -> list[str]:
    tree = parsed_source(source, filename)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            mod = node.module
            if mod.startswith("charlie_work.") and not mod.startswith(
                "charlie_work.attachment_contracts"
            ):
                violations.append(f"{filename}:{node.lineno}: from {mod} import ...")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("charlie_work.") and not alias.name.startswith(
                    "charlie_work.attachment_contracts"
                ):
                    violations.append(f"{filename}:{node.lineno}: import {alias.name}")
    return violations


def test_zero_intra_repo_imports_in_attachment_contracts() -> None:
    violations: list[str] = []
    for py_file in sorted(_SRC_DIR.glob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        violations.extend(_intra_repo_imports(source, str(py_file.relative_to(_SRC_DIR))))
    assert violations == [], (
        "attachment_contracts has intra-repo imports (issue #1544):\n" + "\n".join(violations)
    )


def test_windows_helper_inlined() -> None:
    windows_path = _SRC_DIR / "_windows.py"
    assert windows_path.is_file(), "_windows.py must exist in attachment_contracts/"
    tree = parsed(windows_path)
    func_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert "no_console_window_kwargs" in func_names


def test_windows_helper_matches_subprocess_runner() -> None:
    from charlie_work.attachment_contracts._windows import no_console_window_kwargs as inlined
    from charlie_work.subprocess_runner import no_console_window_kwargs as original

    assert inlined() == original()
    assert inlined(0x00000200) == original(0x00000200)


def test_backtest_uses_inlined_helper() -> None:
    source = (_SRC_DIR / "backtest.py").read_text(encoding="utf-8")
    assert (
        "from charlie_work.attachment_contracts._windows import no_console_window_kwargs" in source
    )
    assert "from charlie_work.subprocess_runner import" not in source


def test_main_uses_inlined_helper() -> None:
    source = (_SRC_DIR / "__main__.py").read_text(encoding="utf-8")
    assert (
        "from charlie_work.attachment_contracts._windows import no_console_window_kwargs" in source
    )
    assert "from charlie_work.subprocess_runner import" not in source


def test_pyproject_declares_requires_python_ge_311() -> None:
    import tomllib

    with (_PKG_DIR / "pyproject.toml").open("rb") as f:
        project = tomllib.load(f)["project"]
    assert project["requires-python"] == ">=3.11"


def test_pyproject_distribution_name() -> None:
    import tomllib

    with (_PKG_DIR / "pyproject.toml").open("rb") as f:
        project = tomllib.load(f)["project"]
    assert project["name"] == "charlie-work-attachment-contracts"


@pytest.mark.skipif(
    not (_PKG_DIR / "build_backend.py").is_file(),
    reason="build_backend.py not present",
)
def test_wheel_builds_and_contains_expected_files(tmp_path: Path) -> None:
    sys.path.insert(0, str(_PKG_DIR))
    try:
        import build_backend

        out_dir = tmp_path / "dist"
        out_dir.mkdir()
        filename = build_backend.build_wheel(str(out_dir))
        whl_path = out_dir / filename
        assert whl_path.is_file(), f"wheel not found: {whl_path}"

        import zipfile

        names = zipfile.ZipFile(whl_path).namelist()
        py_files = sorted(n for n in names if n.endswith(".py") and "dist-info" not in n)
        assert len(py_files) == 16, f"expected 16 .py files, got {len(py_files)}: {py_files}"
        assert "charlie_work/__init__.py" not in names, (
            "wheel must NOT include charlie_work/__init__.py (namespace package)"
        )
        assert "charlie_work/attachment_contracts/_windows.py" in names
        assert "charlie_work/attachment_contracts/baseline_dir.py" in names
    finally:
        sys.path.remove(str(_PKG_DIR))
        sys.modules.pop("build_backend", None)


@pytest.mark.skipif(
    not (_PKG_DIR / "build_backend.py").is_file(),
    reason="build_backend.py not present",
)
def test_wheel_built_from_sdist_contains_source_files(tmp_path: Path) -> None:
    import tarfile
    import zipfile

    sys.path.insert(0, str(_PKG_DIR))
    try:
        import build_backend as in_repo_backend

        sdist_dir = tmp_path / "sdist"
        sdist_dir.mkdir()
        sdist_name = in_repo_backend.build_sdist(str(sdist_dir))
        sdist_path = sdist_dir / sdist_name
        assert sdist_path.is_file(), f"sdist not found: {sdist_path}"

        prefix_dir = tmp_path / "extracted"
        prefix_dir.mkdir()
        with tarfile.open(sdist_path, "r:gz") as tar:
            tar.extractall(prefix_dir, filter="data")  # noqa: S202 -- trusted local build output
        extracted_roots = [p for p in prefix_dir.iterdir() if p.is_dir()]
        assert len(extracted_roots) == 1, f"expected one top-level dir, got {extracted_roots}"
        prefix_root = extracted_roots[0]
        assert (prefix_root / "build_backend.py").is_file(), "backend must be in the sdist prefix"
        assert (prefix_root / "src" / "charlie_work" / "attachment_contracts").is_dir(), (
            "sdist must bundle the source under <prefix>/src/"
        )
    finally:
        sys.path.remove(str(_PKG_DIR))
        sys.modules.pop("build_backend", None)

    sys.path.insert(0, str(prefix_root))
    try:
        sys.modules.pop("build_backend", None)
        import build_backend

        wheel_dir = tmp_path / "wheel"
        wheel_dir.mkdir()
        filename = build_backend.build_wheel(str(wheel_dir))
        whl_path = wheel_dir / filename
        assert whl_path.is_file(), f"wheel from sdist not found: {whl_path}"

        names = zipfile.ZipFile(whl_path).namelist()
        py_files = sorted(n for n in names if n.endswith(".py") and "dist-info" not in n)
        assert len(py_files) == 16, (
            f"wheel built from sdist must contain 16 .py files, got {len(py_files)}: "
            f"{py_files} -- sdist layout detection in _SRC_DIR is broken"
        )
        assert "charlie_work/attachment_contracts/_windows.py" in names
        assert "charlie_work/__init__.py" not in names
    finally:
        sys.path.remove(str(prefix_root))
        sys.modules.pop("build_backend", None)


@pytest.mark.skipif(
    not (_PKG_DIR / "build_backend.py").is_file(),
    reason="build_backend.py not present",
)
def test_wheel_dist_info_dir_matches_version(tmp_path: Path) -> None:
    import shutil
    import zipfile

    tmp_pkg = tmp_path / "pkg"
    tmp_pkg.mkdir()
    shutil.copy2(_PKG_DIR / "build_backend.py", tmp_pkg / "build_backend.py")
    src_dst = tmp_pkg / "src" / "charlie_work" / "attachment_contracts"
    src_dst.mkdir(parents=True)
    for py_file in _SRC_DIR.glob("*.py"):
        shutil.copy2(py_file, src_dst / py_file.name)

    import tomllib

    with (_PKG_DIR / "pyproject.toml").open("rb") as f:
        project = tomllib.load(f)["project"]
    project["version"] = "0.1.2"
    import json

    readme_text = (
        project["readme"]["text"] if isinstance(project["readme"], dict) else project["readme"]
    )
    readme_ct = (
        project["readme"].get("content-type", "text/plain")
        if isinstance(project["readme"], dict)
        else "text/plain"
    )
    lines = [
        "[project]",
        f'name = "{project["name"]}"',
        f'version = "{project["version"]}"',
        f"description = {json.dumps(project['description'])}",
        f'readme = {{ text = {json.dumps(readme_text)}, content-type = "{readme_ct}" }}',
        f'requires-python = "{project["requires-python"]}"',
        f'license = {{ text = "{project["license"]["text"]}" }}',
        f"keywords = {json.dumps(project['keywords'])}",
        "classifiers = [",
    ]
    for cls in project["classifiers"]:
        lines.append(f'    "{cls}",')
    lines.append("]")
    (tmp_pkg / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    sys.path.insert(0, str(tmp_pkg))
    try:
        sys.modules.pop("build_backend", None)
        import build_backend

        wheel_dir = tmp_path / "wheel"
        wheel_dir.mkdir()
        filename = build_backend.build_wheel(str(wheel_dir))
        whl_path = wheel_dir / filename
        assert whl_path.is_file(), f"wheel not found: {whl_path}"

        assert "0.1.2" in filename, f"wheel filename must contain 0.1.2: {filename}"

        names = zipfile.ZipFile(whl_path).namelist()
        dist_info_dirs = sorted({n.split("/")[0] for n in names if ".dist-info" in n})
        assert dist_info_dirs == ["charlie_work_attachment_contracts-0.1.2.dist-info"], (
            f"dist-info dir must track the bumped version, got {dist_info_dirs} -- "
            f"_DIST_INFO is hardcoded instead of derived from project version"
        )
        expected = {
            "charlie_work_attachment_contracts-0.1.2.dist-info/METADATA",
            "charlie_work_attachment_contracts-0.1.2.dist-info/WHEEL",
            "charlie_work_attachment_contracts-0.1.2.dist-info/LICENSE",
            "charlie_work_attachment_contracts-0.1.2.dist-info/RECORD",
        }
        assert expected.issubset(set(names)), f"missing dist-info entries: {expected - set(names)}"
    finally:
        sys.path.remove(str(tmp_pkg))
        sys.modules.pop("build_backend", None)
