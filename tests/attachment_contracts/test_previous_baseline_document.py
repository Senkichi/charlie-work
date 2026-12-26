from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest import mock

import pytest

from charlie_work.attachment_contracts import baseline, baseline_dir
from charlie_work.attachment_contracts.__main__ import _load_previous_baseline_document, main
from charlie_work.attachment_contracts.baseline import BASELINE_DIRNAME, BASELINE_FILENAME


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.stdout.strip()


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "user.email", "test@example.test")
    return repo


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _entry_dict(
    identity: str,
    file: str,
    member_count: int = 10,
    kind: str = "class",
    boundary: float = 4.0,
) -> dict:
    return {
        "kind": kind,
        "identity": identity,
        "file": file,
        "member_count": member_count,
        "boundary": boundary,
        "bumps": [],
    }


def _doc(entries: list[dict], **overrides) -> dict:
    document = {
        "version": 1,
        "generated_by": "test",
        "generated_at": "2026-09-05T00:00:00Z",
        "floor": 4,
        "entries": entries,
    }
    document.update(overrides)
    return document


def _entry_keys(document: dict) -> list[tuple]:
    return sorted(
        (e["kind"], e["identity"], e["file"], e["member_count"], e["boundary"])
        for e in document["entries"]
    )


def test_directory_layout_base_ref_reconstructs_document(git_repo: Path) -> None:
    document = _doc(
        [
            _entry_dict("A", "src/pkg/a.py"),
            _entry_dict("B", "src/pkg/b.py", kind="function", member_count=12, boundary=9.0),
        ]
    )
    baseline_dir.dump(document, git_repo / BASELINE_DIRNAME)
    base_sha = _commit_all(git_repo, "base: directory-layout baseline")

    reconstructed = _load_previous_baseline_document(git_repo, base_sha)

    assert reconstructed is not None
    assert reconstructed["generated_by"] == "test"
    assert reconstructed["floor"] == 4
    assert _entry_keys(reconstructed) == _entry_keys(document)


def test_legacy_single_file_base_ref_falls_back(git_repo: Path) -> None:
    document = _doc([_entry_dict("Legacy", "src/pkg/legacy.py")])
    baseline.dump(document, git_repo / BASELINE_FILENAME)
    base_sha = _commit_all(git_repo, "base: legacy single-file baseline")

    reconstructed = _load_previous_baseline_document(git_repo, base_sha)

    assert reconstructed is not None
    assert [e["identity"] for e in reconstructed["entries"]] == ["Legacy"]


def test_migration_commit_diffs_legacy_base_against_directory_head(git_repo: Path) -> None:
    legacy_document = _doc([_entry_dict("Migrated", "src/pkg/m.py")])
    baseline.dump(legacy_document, git_repo / BASELINE_FILENAME)
    base_sha = _commit_all(git_repo, "base: legacy layout")

    (git_repo / BASELINE_FILENAME).unlink()
    baseline_dir.dump(legacy_document, git_repo / BASELINE_DIRNAME)
    _commit_all(git_repo, "head: migrate to directory layout")

    reconstructed = _load_previous_baseline_document(git_repo, base_sha)

    assert reconstructed is not None
    assert [e["identity"] for e in reconstructed["entries"]] == ["Migrated"]


def test_corrupt_entry_file_at_base_ref_fails_closed(git_repo: Path) -> None:
    document = _doc([_entry_dict("A", "src/pkg/a.py")])
    baseline_dir.dump(document, git_repo / BASELINE_DIRNAME)
    entry_files = list((git_repo / BASELINE_DIRNAME / "entries").rglob("*.json"))
    assert len(entry_files) == 1
    entry_files[0].write_text("{not valid json", encoding="utf-8")
    base_sha = _commit_all(git_repo, "base: corrupt entry file")

    reconstructed = _load_previous_baseline_document(git_repo, base_sha)

    assert reconstructed is None


def test_corrupt_meta_json_at_base_ref_fails_closed(git_repo: Path) -> None:
    document = _doc([_entry_dict("A", "src/pkg/a.py")])
    baseline_dir.dump(document, git_repo / BASELINE_DIRNAME)
    (git_repo / BASELINE_DIRNAME / "meta.json").write_text("not json at all", encoding="utf-8")
    base_sha = _commit_all(git_repo, "base: corrupt meta.json")

    assert _load_previous_baseline_document(git_repo, base_sha) is None


def test_renamed_entry_between_base_and_head_reads_base_ref_content(git_repo: Path) -> None:
    base_document = _doc([_entry_dict("Old", "src/pkg/old.py")])
    baseline_dir.dump(base_document, git_repo / BASELINE_DIRNAME)
    base_sha = _commit_all(git_repo, "base: original entry")

    head_document = _doc([_entry_dict("New", "src/pkg/old.py")])
    baseline_dir.dump(head_document, git_repo / BASELINE_DIRNAME)
    _commit_all(git_repo, "head: renamed entry")

    reconstructed = _load_previous_baseline_document(git_repo, base_sha)

    assert reconstructed is not None
    assert [e["identity"] for e in reconstructed["entries"]] == ["Old"]

    on_disk = baseline_dir.load(git_repo / BASELINE_DIRNAME)
    assert [e["identity"] for e in on_disk["entries"]] == ["New"]


@pytest.fixture
def tampered_directory_baseline_repo(git_repo: Path) -> tuple[Path, str]:
    committed = _doc([_entry_dict("A", "src/pkg/a.py", member_count=10, boundary=4.0)])
    baseline_dir.dump(committed, git_repo / BASELINE_DIRNAME)
    base_sha = _commit_all(git_repo, "base: baseline with A")
    tampered = _doc([_entry_dict("A", "src/pkg/a.py", member_count=11, boundary=4.0)])
    baseline_dir.dump(tampered, git_repo / BASELINE_DIRNAME)
    return git_repo, base_sha


def test_check_tree_base_ref_cli_drives_directory_reconstruction(
    tampered_directory_baseline_repo: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    git_repo, base_sha = tampered_directory_baseline_repo

    with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
        rc = main(
            [
                "check-tree",
                "--root",
                str(git_repo),
                "--base-ref",
                base_sha,
                "--report-only",
            ]
        )

    assert rc == 0
    findings = json.loads(capsys.readouterr().out)
    assert any(
        "baseline member_count" in finding["message"] and "10 -> 11" in finding["message"]
        for finding in findings
    )
    assert popen.call_count <= 2
