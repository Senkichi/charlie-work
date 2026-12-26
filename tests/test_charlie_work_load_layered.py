from __future__ import annotations

import logging
from pathlib import Path

import pytest

from charlie_work.config import load_config


def test_load_state_quarantines_corrupt_file(tmp_path: Path) -> None:
    from charlie_work.state import load_state as _load

    state_path = tmp_path / "state.json"
    state_path.write_text("{truncated garbage", encoding="utf-8")

    state = _load(state_path)

    assert state["issues"] == {}
    assert not state_path.exists()
    quarantined = list(tmp_path.glob("state.json.corrupt-*"))
    assert len(quarantined) == 1
    assert "truncated garbage" in quarantined[0].read_text(encoding="utf-8")


def test_load_layered_config_require_global_raises_on_absent(tmp_path: Path) -> None:
    from charlie_work.config import ConfigError
    from charlie_work.global_config import load_layered_config

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)

    with pytest.raises(ConfigError) as exc_info:
        load_layered_config(
            repo_root,
            None,
            fleet_dir_override=str(fleet_dir_path),
            require_global=True,
        )
    message = str(exc_info.value)
    assert str(fleet_dir_path / "config.yaml") in message, "the expected path must be named"
    assert "absent" in message, (
        f"an absent global layer must read as absent, not collapse to a bare failure: {message!r}"
    )

    config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))
    default_config = load_config(None)
    assert config.labels.ready == default_config.labels.ready


def test_load_layered_config_require_global_raises_on_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    from charlie_work.config import ConfigError
    from charlie_work.global_config import load_layered_config

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)
    global_config_path = fleet_dir_path / "config.yaml"
    global_config_path.write_text("dispatch: {}\n", encoding="utf-8")

    real_stat = Path.stat

    def not_a_dir(self: Path, *args: object, **kwargs: object) -> object:
        if self == global_config_path:
            raise NotADirectoryError(errno.ENOTDIR, "Not a directory")
        return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", not_a_dir)

    assert global_config_path.exists() is False

    with pytest.raises(ConfigError) as exc_info:
        load_layered_config(
            repo_root,
            None,
            fleet_dir_override=str(fleet_dir_path),
            require_global=True,
        )
    message = str(exc_info.value)
    assert "UNREADABLE" in message, (
        f"an unreachable global layer must not read as absent: {message!r}"
    )
    assert "NotADirectoryError" in message, "the cause must survive into the error"
    assert "absent" not in message, "an unreachable path is not absent"


def test_load_layered_config_require_global_present_loads(tmp_path: Path) -> None:
    from charlie_work.global_config import load_layered_config

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)
    (fleet_dir_path / "config.yaml").write_text(
        "dispatch:\n  max_concurrent_sessions: 5\n", encoding="utf-8"
    )

    config = load_layered_config(
        repo_root,
        None,
        fleet_dir_override=str(fleet_dir_path),
        require_global=True,
    )
    assert config.dispatch.max_concurrent_sessions == 5


def test_load_layered_config_require_global_present_but_invalid_keeps_per_repo(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from charlie_work.global_config import load_layered_config

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)

    global_config_path = fleet_dir_path / "config.yaml"
    global_config_path.write_text("unknown_section:\n  foo: bar\n", encoding="utf-8")

    repo_config_path = repo_root / "orchestrator.config.yaml"
    repo_config_path.write_text("dispatch:\n  max_concurrent_sessions: 7\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="charlie_work.global_config"):
        config = load_layered_config(
            repo_root,
            None,
            fleet_dir_override=str(fleet_dir_path),
            require_global=True,
        )

    assert config.dispatch.max_concurrent_sessions == 7

    warning = "\n".join(
        r.getMessage() for r in caplog.records if "global layer was discarded" in r.getMessage()
    )
    assert warning, "discarding an invalid global layer must be logged as a warning"
    assert str(global_config_path) in warning, "the warning must name the global path"


def test_load_layered_config_discard_warning_names_the_failing_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from charlie_work.global_config import load_layered_config

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)

    global_config_path = fleet_dir_path / "config.yaml"
    global_config_path.write_text("claude_code:\n  max_concurrent_sessions: 3\n", encoding="utf-8")
    (repo_root / "orchestrator.config.yaml").write_text(
        "dispatch:\n  max_concurrent_sessions: 7\n", encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING, logger="charlie_work.global_config"):
        config = load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))

    assert config.dispatch.max_concurrent_sessions == 7

    warnings = [r for r in caplog.records if "global layer was discarded" in r.getMessage()]
    assert len(warnings) == 1, "the discard must still be reported exactly once"
    warning = warnings[0].getMessage()
    assert warning.startswith("Layered config: merged load failed validation;")
    assert str(global_config_path) in warning, "the warning must still name the global path"
    assert "claude_code" in warning, "the failing section must be named"
    assert "unknown key(s) max_concurrent_sessions" in warning, "the failing key must be named"


def test_layered_config_logs_whether_global_layer_was_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from charlie_work.global_config import load_layered_config

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    fleet_dir_path = tmp_path / "fleet"
    fleet_dir_path.mkdir(parents=True, exist_ok=True)

    with caplog.at_level(logging.DEBUG, logger="charlie_work.global_config"):
        load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))
    absent_line = "\n".join(
        r.getMessage() for r in caplog.records if "Layered config" in r.getMessage()
    )
    assert "absent" in absent_line, f"absent global layer not reported: {absent_line!r}"
    assert str(fleet_dir_path / "config.yaml") in absent_line, "the path itself must be logged"

    caplog.clear()
    (fleet_dir_path / "config.yaml").write_text(
        "dispatch:\n  max_concurrent_sessions: 5\n", encoding="utf-8"
    )
    with caplog.at_level(logging.DEBUG, logger="charlie_work.global_config"):
        load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))
    present_line = "\n".join(
        r.getMessage() for r in caplog.records if "Layered config" in r.getMessage()
    )
    assert "present" in present_line, f"present global layer not reported: {present_line!r}"
    assert "absent" not in present_line, "a present layer must not read as absent"
    assert "dispatch" in present_line, "the sections actually read must be named"
    assert "bytes=" in present_line, "same vocabulary as the supervisor's INFO line"

    caplog.clear()
    (fleet_dir_path / "config.yaml").write_text("", encoding="utf-8")
    with caplog.at_level(logging.DEBUG, logger="charlie_work.global_config"):
        load_layered_config(repo_root, None, fleet_dir_override=str(fleet_dir_path))
    empty_line = "\n".join(
        r.getMessage() for r in caplog.records if "Layered config" in r.getMessage()
    )
    assert "bytes=0" in empty_line, f"a truncated global layer must be visible: {empty_line!r}"
    assert "absent" not in empty_line, "an empty file is present-but-empty, not absent"
    assert "(none)" in empty_line, "an empty file contributes no sections"
