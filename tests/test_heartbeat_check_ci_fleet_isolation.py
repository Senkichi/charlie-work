from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path
from _src_ast import parsed

_HEARTBEAT_CHECK = Path(__file__).parent.parent / "scripts" / "heartbeat_check.py"
_EVENT_ALARMS = Path(__file__).parent.parent / "scripts" / "heartbeat_event_alarms.py"
_ARMABLE_GATE = Path(__file__).parent.parent / "scripts" / "heartbeat_armable_gate.py"
_STALE_MENTIONS = Path(__file__).parent.parent / "scripts" / "heartbeat_stale_mentions.py"
_EVENT_KINDS = Path(__file__).parent.parent / "src" / "charlie_work" / "event_kinds.py"


def _module_scope_imports(path: Path) -> set[str]:
    names: set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(parsed(path))
    return names


def test_heartbeat_check_never_imports_instrumentation_or_ci_fleet() -> None:
    offenders = sorted(
        f"{path.name}: {name}"
        for path in (_HEARTBEAT_CHECK, _EVENT_ALARMS, _ARMABLE_GATE, _STALE_MENTIONS)
        for name in _module_scope_imports(path)
        if name == "ci_fleet"
        or name.startswith("ci_fleet.")
        or name == "charlie_work.instrumentation"
        or name.startswith("charlie_work.instrumentation.")
    )
    assert not offenders, (
        f"a heartbeat script imports a ci_fleet-reachable module at module scope: "
        f"{offenders}. These scripts must stay importable when ci_fleet is broken "
        "or absent -- import EXPECTED_OPERATIONAL_KINDS (or anything else shared "
        "with the package) from charlie_work.event_kinds, never from "
        "charlie_work.instrumentation."
    )


def test_event_kinds_is_a_genuine_leaf_module() -> None:
    offenders = sorted(
        name for name in _module_scope_imports(_EVENT_KINDS) if name != "__future__"
    )
    assert not offenders, (
        f"charlie_work/event_kinds.py imports {offenders} -- it must stay stdlib-only "
        "(no charlie_work or ci_fleet imports) so heartbeat_check.py can import "
        "EXPECTED_OPERATIONAL_KINDS from it unconditionally."
    )


_BLOCKER = '''
import sys


class _CiFleetBlocker:
    """Make ci_fleet look genuinely absent, not merely unimported."""

    def find_spec(self, name, path=None, target=None):
        if name == "ci_fleet" or name.startswith("ci_fleet."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


sys.meta_path.insert(0, _CiFleetBlocker())
'''


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("CI_FLEET_MAP")}


def _run_blocked(body: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-c", _BLOCKER + textwrap.dedent(body)],
        capture_output=True,
        text=True,
        env=_clean_env(),
    )


def test_the_ci_fleet_blocker_actually_blocks() -> None:
    control = subprocess.run(
        [sys.executable, "-c", "import ci_fleet; print('PRESENT')"],
        capture_output=True,
        text=True,
        env=_clean_env(),
    )
    assert control.returncode == 0 and "PRESENT" in control.stdout, (
        "fixture premise gone: ci_fleet is not importable even without the blocker, "
        f"so this file can no longer prove anything.\n{control.stderr}"
    )

    blocked = _run_blocked("import ci_fleet")
    assert blocked.returncode != 0, "blocker did not block; the runtime test below is vacuous"
    assert "ci_fleet" in blocked.stderr


def test_heartbeat_check_imports_with_ci_fleet_absent() -> None:
    result = _run_blocked(
        f"""
        import importlib.util
        import sys

        spec = importlib.util.spec_from_file_location(
            "heartbeat_check", r"{_HEARTBEAT_CHECK}"
        )
        module = importlib.util.module_from_spec(spec)
        # Registered before exec_module -- required for `from __future__ import
        # annotations` dataclasses to resolve their string annotations during
        # class creation (issue #1023; see tests/_script_loader.py).
        sys.modules["heartbeat_check"] = module
        spec.loader.exec_module(module)
        assert module.EXPECTED_OPERATIONAL_KINDS, "frozenset must be non-empty"
        print("IMPORT_OK", sorted(module.EXPECTED_OPERATIONAL_KINDS))
        """
    )
    assert result.returncode == 0, (
        "heartbeat_check.py failed to import with ci_fleet absent -- exactly the "
        f"failure class it exists to report:\n{result.stderr}"
    )
    assert "IMPORT_OK" in result.stdout


_CHARLIE_WORK_BLOCKER = '''
import sys


class _CharlieWorkBlocker:
    """Make charlie_work look genuinely absent, not merely unimported."""

    def find_spec(self, name, path=None, target=None):
        if name == "charlie_work" or name.startswith("charlie_work."):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None


sys.meta_path.insert(0, _CharlieWorkBlocker())
'''


def _run_charlie_work_blocked(body: str) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        [sys.executable, "-c", _CHARLIE_WORK_BLOCKER + textwrap.dedent(body)],
        capture_output=True,
        text=True,
        env=_clean_env(),
    )


def test_the_charlie_work_blocker_actually_blocks() -> None:
    control = subprocess.run(
        [sys.executable, "-c", "import charlie_work; print('PRESENT')"],
        capture_output=True,
        text=True,
        env=_clean_env(),
    )
    assert control.returncode == 0 and "PRESENT" in control.stdout, (
        "fixture premise gone: charlie_work is not importable even without the "
        f"blocker, so this file can no longer prove anything.\n{control.stderr}"
    )

    blocked = _run_charlie_work_blocked("import charlie_work")
    assert blocked.returncode != 0, "blocker did not block; the runtime test below is vacuous"
    assert "charlie_work" in blocked.stderr


def test_heartbeat_check_imports_with_charlie_work_absent() -> None:
    result = _run_charlie_work_blocked(
        f"""
        import importlib.util
        import sys

        spec = importlib.util.spec_from_file_location(
            "heartbeat_check", r"{_HEARTBEAT_CHECK}"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules["heartbeat_check"] = module
        spec.loader.exec_module(module)
        assert module.EXPECTED_OPERATIONAL_KINDS == frozenset(), (
            "must degrade to empty, not raise, not stay populated: "
            f"{{module.EXPECTED_OPERATIONAL_KINDS!r}}"
        )
        print("IMPORT_OK")
        """
    )
    assert result.returncode == 0, (
        "heartbeat_check.py failed to import with charlie_work absent -- exactly "
        f"the failure class the finding named:\n{result.stderr}"
    )
    assert "IMPORT_OK" in result.stdout


_SUPERVISOR_PROBE = """
import importlib.util, sys
from datetime import datetime, timezone

spec = importlib.util.spec_from_file_location("heartbeat_check", r"{script}")
module = importlib.util.module_from_spec(spec)
sys.modules["heartbeat_check"] = module
spec.loader.exec_module(module)
report = module.Report()
module.check_supervisor_heartbeat(report)
for line in report.lines:
    print(line)
"""


def _write_heartbeat(fleet: Path, last_beat: datetime, exited_at: str | None = None) -> None:
    fleet.mkdir(parents=True, exist_ok=True)
    (fleet / "supervisor-heartbeat.json").write_text(
        json.dumps(
            {
                "last_beat_at": last_beat.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "pid": 7,
                "exited_at": exited_at,
                "max_pass_runtime_seconds": 1800,
            }
        ),
        encoding="utf-8",
    )


def _run_probe(script: Path, fleet: Path) -> "subprocess.CompletedProcess[str]":
    env = {**os.environ, "CHARLIE_WORK_FLEET_DIR": str(fleet)}
    return subprocess.run(
        [
            sys.executable,
            "-c",
            _CHARLIE_WORK_BLOCKER + textwrap.dedent(_SUPERVISOR_PROBE.format(script=script)),
        ],
        capture_output=True,
        text=True,
        env=env,
    )


def test_blocked_charlie_work_still_yields_real_supervisor_verdicts(tmp_path: Path) -> None:
    fresh = tmp_path / "fresh"
    _write_heartbeat(fresh, datetime.now(timezone.utc) - timedelta(minutes=5))
    ok = _run_probe(_HEARTBEAT_CHECK, fresh)
    assert ok.returncode == 0, ok.stderr
    assert ok.stdout.startswith("OK supervisor-heartbeat:"), ok.stdout
    assert "cannot evaluate" not in ok.stdout

    stale = tmp_path / "stale"
    _write_heartbeat(stale, datetime.now(timezone.utc) - timedelta(days=3))
    bad = _run_probe(_HEARTBEAT_CHECK, stale)
    assert bad.returncode == 0, bad.stderr
    assert "ANOMALY supervisor-heartbeat" in bad.stdout, bad.stdout
    assert "cannot evaluate" not in bad.stdout


def test_both_import_paths_unavailable_reports_loud_anomaly(tmp_path: Path) -> None:
    scripts = tmp_path / "repo" / "scripts"
    scripts.mkdir(parents=True)
    for sibling in _HEARTBEAT_CHECK.parent.glob("heartbeat_*.py"):
        shutil.copy(sibling, scripts / sibling.name)
    fleet = tmp_path / "fleet"
    _write_heartbeat(fleet, datetime.now(timezone.utc) - timedelta(minutes=5))
    result = _run_probe(scripts / "heartbeat_check.py", fleet)
    assert result.returncode == 0, result.stderr
    assert "ANOMALY supervisor-heartbeat" in result.stdout, result.stdout
    assert "cannot evaluate" in result.stdout
