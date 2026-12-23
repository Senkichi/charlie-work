from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

import conftest
from charlie_work import atomic_write
from charlie_work.atomic_write import (
    write_bytes_atomic,
    write_json_atomic,
    write_text_atomic,
)


def test_write_json_atomic_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "state.json"
    write_json_atomic(path, {"b": 2, "a": 1})
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1, "b": 2}
    assert path.read_text(encoding="utf-8").endswith("}\n")
    assert not list(tmp_path.rglob("*.tmp"))


def test_write_text_and_bytes_atomic(tmp_path: Path) -> None:
    text_path = tmp_path / "note.md"
    write_text_atomic(text_path, "hello\nworld")
    assert text_path.read_text(encoding="utf-8") == "hello\nworld"

    bin_path = tmp_path / "blob.bin"
    write_bytes_atomic(bin_path, b"\x00\x01\xff")
    assert bin_path.read_bytes() == b"\x00\x01\xff"


def test_each_write_uses_a_unique_temp_name(tmp_path: Path, patch_path_replace) -> None:
    path = tmp_path / "cache.json"
    used: list[Path] = []
    real_replace = Path.replace

    def _spy(self: Path, target: object) -> Path:
        used.append(self)
        return real_replace(self, target)

    patch_path_replace(_spy, scope=tmp_path)
    write_json_atomic(path, {"n": 1})
    write_json_atomic(path, {"n": 2})

    assert len(used) == 2
    assert used[0] != used[1]
    for tmp in used:
        assert tmp.parent == path.parent
        assert tmp.name.startswith(f"{path.stem}.")
        assert tmp.name.endswith(f"{path.suffix}.tmp")


def test_concurrent_writers_use_distinct_temp_files(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    path = tmp_path / "cache.json"
    barrier = threading.Barrier(2, timeout=30)
    rendezvous_done = threading.Event()
    hook_entered = threading.Event()
    used: list[Path] = []
    real_replace = Path.replace
    errors: list[BaseException] = []

    foreign_dir = tmp_path_factory.mktemp("foreign")
    foreign_tmp = foreign_dir / "issue-1514.api.terminal.0000.json.tmp"
    foreign_dst = foreign_dir / "issue-1514.api.terminal.json"
    foreign_tmp.write_text("{}\n", encoding="utf-8")

    def _blocking_replace(self: Path, target: object) -> Path:
        used.append(self)
        hook_entered.set()
        if not rendezvous_done.is_set():
            barrier.wait()
            rendezvous_done.set()
        return real_replace(self, target)

    def _write(payload: dict) -> None:
        try:
            write_json_atomic(path, payload)
        except BaseException as exc:  # noqa: BLE001 - collected for the assert
            errors.append(exc)

    def _foreign_replace() -> None:
        try:
            hook_entered.wait(timeout=30)
            foreign_tmp.replace(foreign_dst)
        except BaseException as exc:  # noqa: BLE001 - collected for the assert
            errors.append(exc)

    monkeypatch = pytest.MonkeyPatch()
    conftest.patch_path_replace(monkeypatch, _blocking_replace, scope=tmp_path)
    threads = [threading.Thread(target=_write, args=({"writer": i},)) for i in range(2)]
    foreign = threading.Thread(target=_foreign_replace)
    try:
        foreign.start()
        for thread in threads:
            thread.start()
        for thread in (*threads, foreign):
            thread.join(timeout=30)
    finally:
        monkeypatch.undo()

    assert not any(thread.is_alive() for thread in (*threads, foreign)), "barrier deadlock"
    assert errors == []
    assert foreign_dst.read_text(encoding="utf-8") == "{}\n"
    assert not foreign_tmp.exists()
    assert len(set(used)) == 2
    assert used[0] != used[1]
    assert json.loads(path.read_text(encoding="utf-8")) in ({"writer": 0}, {"writer": 1})
    assert not list(tmp_path.glob("*.tmp"))


def test_permission_error_on_replace_retries_then_succeeds(
    tmp_path: Path, patch_path_replace
) -> None:
    path = tmp_path / "cache.json"
    path.write_text('{"old": true}', encoding="utf-8")
    calls: list[Path] = []
    real_replace = Path.replace

    def _flaky(self: Path, target: object) -> Path:
        calls.append(self)
        if len(calls) <= 2:
            raise PermissionError(5, "Access is denied")
        return real_replace(self, target)

    patch_path_replace(_flaky, scope=tmp_path)
    write_json_atomic(path, {"new": True})

    assert len(calls) == 3
    assert json.loads(path.read_text(encoding="utf-8")) == {"new": True}
    assert not list(tmp_path.glob("*.tmp"))


def test_permission_error_exhaustion_raises_and_cleans_up(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, patch_path_replace
) -> None:
    path = tmp_path / "cache.json"
    path.write_text('{"old": true}', encoding="utf-8")
    calls: list[Path] = []
    hook_entered = threading.Event()
    foreign_done = threading.Event()
    errors: list[BaseException] = []

    foreign_dir = tmp_path_factory.mktemp("foreign")
    foreign_tmp = foreign_dir / "foreign.json.tmp"
    foreign_dst = foreign_dir / "foreign.json"
    foreign_tmp.write_text("{}\n", encoding="utf-8")

    def _failing(self: Path, target: object) -> Path:
        calls.append(self)
        hook_entered.set()
        foreign_done.wait(timeout=30)
        raise PermissionError(5, "Access is denied")

    def _foreign_replace() -> None:
        try:
            hook_entered.wait(timeout=30)
            foreign_tmp.replace(foreign_dst)
        except BaseException as exc:  # noqa: BLE001 - collected for the assert
            errors.append(exc)
        finally:
            foreign_done.set()

    patch_path_replace(_failing, scope=tmp_path)
    foreign = threading.Thread(target=_foreign_replace)
    foreign.start()
    try:
        with pytest.raises(PermissionError):
            write_json_atomic(path, {"new": True})
    finally:
        foreign.join(timeout=30)

    assert not foreign.is_alive(), "foreign replace thread wedged"
    assert errors == []
    assert foreign_dst.read_text(encoding="utf-8") == "{}\n"
    assert not foreign_tmp.exists()
    assert len(calls) == atomic_write.REPLACE_ATTEMPTS
    assert json.loads(path.read_text(encoding="utf-8")) == {"old": True}
    assert not list(tmp_path.glob("*.tmp"))


def test_non_permission_oserror_does_not_retry_but_cleans_up(
    tmp_path: Path, patch_path_replace
) -> None:
    path = tmp_path / "cache.json"
    calls: list[Path] = []

    def _failing(self: Path, target: object) -> Path:
        calls.append(self)
        raise OSError("disk gone")

    patch_path_replace(_failing, scope=tmp_path)
    with pytest.raises(OSError, match="disk gone"):
        write_json_atomic(path, {"x": 1})

    assert len(calls) == 1
    assert not path.exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_serialization_failure_leaves_no_destination_and_no_orphan(tmp_path: Path) -> None:
    path = tmp_path / "record.json"
    with pytest.raises(TypeError):
        write_json_atomic(path, {"bad": Path("/not/serializable")})

    assert not path.exists()
    assert not list(tmp_path.glob("*.tmp"))
