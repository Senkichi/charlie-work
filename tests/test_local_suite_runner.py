"""Direct pins for the detached local merge-gate suite runner."""

from __future__ import annotations

from types import SimpleNamespace

from charlie_work import local_suite_runner


def test_launch_suite_gate_scrubs_stale_artifacts_before_spawning(tmp_path, monkeypatch) -> None:
    paths = local_suite_runner.suite_gate_paths(tmp_path, 7)
    paths.gate_dir.mkdir(parents=True)
    paths.result.write_text('{"ok": true}\n', encoding="utf-8")
    paths.pid_file.write_text('{"pid": 1}\n', encoding="utf-8")
    paths.runner_stderr.write_text("stale runner stderr\n", encoding="utf-8")

    at_spawn: dict[str, object] = {}

    def _popen_stub(*args, **kwargs):
        at_spawn["result_exists"] = paths.result.exists()
        at_spawn["pid_file_exists"] = paths.pid_file.exists()
        at_spawn["runner_stderr"] = paths.runner_stderr.read_text(encoding="utf-8")
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(local_suite_runner, "popen_worker", _popen_stub)
    monkeypatch.setattr(local_suite_runner, "get_process_start_time", lambda pid: 123.5)

    launch = local_suite_runner.launch_suite_gate(
        tmp_path,
        ["python", "-c", "pass"],
        paths=paths,
        head_sha="new",
        base_sha="b",
    )

    assert launch.ok
    assert launch.pid == 4242
    assert at_spawn == {
        "result_exists": False,
        "pid_file_exists": False,
        "runner_stderr": "",
    }
