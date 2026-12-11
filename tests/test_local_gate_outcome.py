"""Import-cost and re-export guards for the local merge gate's pure package."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"


def test_local_gate_import_loads_no_process_or_sqlite_code() -> None:
    driver = (
        "import sys\n"
        "import charlie_work.local_gate\n"
        "for name in ('charlie_work.instrumentation', 'charlie_work.local_suite_runner', 'sqlite3'):\n"
        "    print(f'{name}={name in sys.modules}')\n"
    )
    env = dict(os.environ)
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
