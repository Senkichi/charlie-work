"""Import-cost and re-export guards for the local merge gate's pure package."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
_STARTUP_HOOK_ENV_VARS = frozenset({"COVERAGE_PROCESS_START", "COVERAGE_PROCESS_CONFIG"})


def _probe_env() -> dict[str, str]:
    """The environment minus the test runner's child-process startup hooks.

    The nightly's map mode sets ``CI_FLEET_MAP_NODEID`` and
    ``COVERAGE_PROCESS_START`` around every test. Both are acted on by `.pth`
    files at interpreter startup -- before this probe can measure anything:
    the ci-fleet hook imports ``ci_fleet``, and coverage imports ``sqlite3``.
    Import isolation is a property of ``charlie_work.local_gate``, so those
    runner hooks do not belong in its measurement child.
    """
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("CI_FLEET_MAP") and key not in _STARTUP_HOOK_ENV_VARS
    }


def test_probe_env_drops_runner_startup_hooks(monkeypatch) -> None:
    monkeypatch.setenv("CI_FLEET_MAP", "1")
    monkeypatch.setenv("CI_FLEET_MAP_NODEID", "tests/test_local_gate_outcome.py::probe")
    monkeypatch.setenv("COVERAGE_PROCESS_START", "child.coveragerc")
    monkeypatch.setenv("COVERAGE_PROCESS_CONFIG", "serialized-config")
    monkeypatch.setenv("UNRELATED", "kept")

    env = _probe_env()

    assert "CI_FLEET_MAP" not in env
    assert "CI_FLEET_MAP_NODEID" not in env
    assert "COVERAGE_PROCESS_START" not in env
    assert "COVERAGE_PROCESS_CONFIG" not in env
    assert env["UNRELATED"] == "kept"


def test_local_gate_import_loads_no_process_or_sqlite_code() -> None:
    driver = (
        "import sys\n"
        "import charlie_work.local_gate\n"
        "for name in ('charlie_work.instrumentation', 'charlie_work.local_suite_runner', 'sqlite3'):\n"
        "    print(f'{name}={name in sys.modules}')\n"
    )
    env = _probe_env()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + existing if existing else "")

    result = subprocess.run(
        [sys.executable, "-c", driver],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(SRC.parent),
    )

    assert result.returncode == 0, f"stderr={result.stderr[:500]}"
    loaded = dict(line.split("=", 1) for line in result.stdout.strip().splitlines())
    assert loaded == {
        "charlie_work.instrumentation": "False",
        "charlie_work.local_suite_runner": "False",
        "sqlite3": "False",
    }


def test_infra_module_reexports_the_moved_names() -> None:
    import charlie_work.local_gate.outcome as outcome
    import charlie_work.local_gate_infra as infra

    assert infra.SuiteOutcome is outcome.SuiteOutcome
    assert infra.classify_suite_outcome is outcome.classify_suite_outcome
    assert infra.has_pytest_summary is outcome.has_pytest_summary
    assert (
        infra.LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
        is outcome.LOCAL_SUITE_GATE_MAX_INFRA_RELAUNCHES
    )
