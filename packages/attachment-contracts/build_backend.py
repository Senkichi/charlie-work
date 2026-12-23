from __future__ import annotations

import base64
import csv
import hashlib
import io
import os
import re
import tarfile
import tomllib
import zipfile
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SDIST_SRC_DIR = _HERE / "src" / "charlie_work" / "attachment_contracts"
_REPO_SRC_DIR = _HERE.parent.parent / "src" / "charlie_work" / "attachment_contracts"
_SRC_DIR = _SDIST_SRC_DIR if _SDIST_SRC_DIR.is_dir() else _REPO_SRC_DIR


def _read_project() -> dict:
    with (_HERE / "pyproject.toml").open("rb") as f:
        return tomllib.load(f)["project"]


def _normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _wheel_filename(name: str, version: str) -> str:
    return f"{_normalize_name(name).replace('-', '_')}-{version}-py3-none-any.whl"


def _dist_info_dir(name: str, version: str) -> str:
    return f"{_normalize_name(name).replace('-', '_')}-{version}.dist-info"


def _metadata_payload(project: dict) -> str:
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {project['name']}",
        f"Version: {project['version']}",
        f"Summary: {project['description']}",
        f"Requires-Python: {project['requires-python']}",
        f"License: {project['license']['text']}",
    ]
    for kw in project.get("keywords", []):
        pass
    if project.get("keywords"):
        lines.append(f"Keywords: {','.join(project['keywords'])}")
    for cls in project.get("classifiers", []):
        lines.append(f"Classifier: {cls}")
    readme = project.get("readme", {})
    if isinstance(readme, dict) and "text" in readme:
        lines.append(f"Description-Content-Type: {readme.get('content-type', 'text/plain')}")
        lines.append("")
        lines.append(readme["text"])
    return "\n".join(lines) + "\n"


def _record_hash(data: bytes) -> tuple[str, str]:
    digest = hashlib.sha256(data).digest()
    return "sha256=" + base64.urlsafe_b64encode(digest).rstrip(b"=").decode(), str(len(data))


def build_wheel(
    wheel_directory: str,
    config_settings: dict | None = None,
    metadata_directory: str | None = None,
) -> str:
    project = _read_project()
    name = project["name"]
    version = project["version"]
    filename = _wheel_filename(name, version)
    dist_info = _dist_info_dir(name, version)
    wheel_path = os.path.join(wheel_directory, filename)

    records: list[list[str]] = []
    all_entries: list[tuple[str, bytes]] = []

    for py_file in sorted(_SRC_DIR.glob("*.py")):
        arcname = f"charlie_work/attachment_contracts/{py_file.name}"
        data = py_file.read_bytes()
        all_entries.append((arcname, data))

    metadata = _metadata_payload(project).encode()
    all_entries.append((f"{dist_info}/METADATA", metadata))

    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: charlie-work-attachment-contracts-build-backend (0.1.1)\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode()
    all_entries.append((f"{dist_info}/WHEEL", wheel_meta))

    license_text = project["license"]["text"]
    all_entries.append(
        (
            f"{dist_info}/LICENSE",
            f"MIT License\n\nCopyright (c) 2026 Senkichi\n\n{license_text}\n".encode(),
        )
    )

    for arcname, data in all_entries:
        h, size = _record_hash(data)
        records.append([arcname, h, size])
    records.append([f"{dist_info}/RECORD", "", ""])

    record_data = io.StringIO()
    writer = csv.writer(record_data, lineterminator="\n")
    writer.writerows(records)
    all_entries.append((f"{dist_info}/RECORD", record_data.getvalue().encode()))

    os.makedirs(wheel_directory, exist_ok=True)
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in sorted(all_entries, key=lambda e: e[0]):
            info = zipfile.ZipInfo(arcname)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, data)

    return filename


def build_sdist(
    sdist_directory: str,
    config_settings: dict | None = None,
) -> str:
    project = _read_project()
    name = project["name"]
    version = project["version"]
    sdist_name = f"{_normalize_name(name).replace('-', '_')}-{version}.tar.gz"
    sdist_path = os.path.join(sdist_directory, sdist_name)
    os.makedirs(sdist_directory, exist_ok=True)

    prefix = f"{_normalize_name(name).replace('-', '_')}-{version}"
    with tarfile.open(sdist_path, "w:gz") as tar:
        _add_to_tar(tar, _HERE / "pyproject.toml", f"{prefix}/pyproject.toml")
        _add_to_tar(tar, _HERE / "build_backend.py", f"{prefix}/build_backend.py")
        pkg_info = _metadata_payload(project).encode()
        info = tarfile.TarInfo(name=f"{prefix}/PKG-INFO")
        info.size = len(pkg_info)
        info.mode = 0o644
        tar.addfile(info, io.BytesIO(pkg_info))
        for py_file in sorted(_SRC_DIR.glob("*.py")):
            _add_to_tar(
                tar, py_file, f"{prefix}/src/charlie_work/attachment_contracts/{py_file.name}"
            )

    return sdist_name


def _add_to_tar(tar: tarfile.TarFile, path: Path, arcname: str) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = path.stat().st_size
    info.mode = 0o644
    with path.open("rb") as f:
        tar.addfile(info, f)
