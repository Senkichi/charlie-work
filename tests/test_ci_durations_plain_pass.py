from __future__ import annotations

from pathlib import Path

import pytest

from _ci_step_runner import find_step, load_workflow, run_step

WF = load_workflow()
JOBS = WF["jobs"]
SHARD = find_step(WF, "tests-shard", "Run test shard")
REFRESH = find_step(WF, "tests-shard", "Refresh test durations")
STORE = "--store-durations"
SPLIT_FLAGS = ("--splits", "--group", "--splitting-algorithm", "--durations-path")
MAP_ENV = ("CI_FLEET_MAP", "COVERAGE_CORE", "CI_FLEET_MAP_NODEID", "COVERAGE_PROCESS_START")

SHIM = r"""#!/usr/bin/env bash
{
  printf 'uv'; printf ' %s' "$@"
  printf ' | ledger=%s map=%s core=%s nodeid=%s start=%s\n' \
    "${CI_FLEET_LEDGER:-}" "${CI_FLEET_MAP:-}" "${COVERAGE_CORE:-}" \
    "${CI_FLEET_MAP_NODEID:-}" "${COVERAGE_PROCESS_START:-}"
} >> "$FAKE_CMD_LOG"
case "$*" in
  *"map prepare"*) [ "${FAKE_PREPARE_RC:-0}" = 0 ] || exit "$FAKE_PREPARE_RC"
    printf -- '-p\r\nci_fleet.selection.map_mode\r\n'; exit 0;;
esac
exit "${FAKE_UV_RC:-0}"
"""


def _run(step: dict, tmp_path: Path, **env: str) -> tuple[int, list[str]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text(SHIM, encoding="utf-8", newline="\n")
    shim.chmod(0o755)
    log = tmp_path / "cmds.log"
    log.write_text("", encoding="utf-8")
    base = {
        "SPLITS": "3",
        "GROUP": "2",
        "REPO": "owner/repo-a",
        "BASE_SHA": "b" * 40,
        "FAKE_CMD_LOG": log.as_posix(),
        **dict.fromkeys(MAP_ENV, ""),
    }
    result = run_step(step, tmp_path, {**base, **env})
    calls = [c for c in log.read_text(encoding="utf-8").splitlines() if " pytest " in c]
    return result.returncode, calls


def _flag_values(call: str) -> dict[str, str]:
    tokens = call.split(" | ")[0].split()
    return {flag: tokens[tokens.index(flag) + 1] for flag in SPLIT_FLAGS}


def test_exactly_one_step_stores_durations_and_it_is_the_refresh() -> None:
    writers = [
        (job_id, step.get("name"))
        for job_id, job in JOBS.items()
        for step in job.get("steps", [])
        if STORE in str(step.get("run", ""))
    ]
    assert writers == [("tests-shard", "Refresh test durations")]


@pytest.mark.parametrize(
    ("event", "map_input", "prepare_ok"),
    [
        ("schedule", "", True),
        ("schedule", "", False),
        ("workflow_dispatch", "true", True),
        ("workflow_dispatch", "false", True),
        ("pull_request", "", True),
        ("push", "", True),
    ],
)
def test_the_shard_step_never_stores_durations(
    tmp_path: Path, event: str, map_input: str, prepare_ok: bool
) -> None:
    code, calls = _run(
        SHARD,
        tmp_path,
        EVENT_NAME=event,
        MAP_INPUT=map_input,
        FAKE_UV_RC="0",
        **({} if prepare_ok else {"FAKE_PREPARE_RC": "1"}),
    )
    assert code == 0
    assert calls, "the shard step ran no pytest"
    assert not [c for c in calls if STORE in c]


def test_the_refresh_pass_runs_one_plain_recorded_free_pytest(tmp_path: Path) -> None:
    code, calls = _run(REFRESH, tmp_path)
    assert code == 0
    assert calls == [
        "uv run --no-sync pytest --tb=short -n auto --dist=loadfile --splits 3 --group 2 "
        "--splitting-algorithm duration_based_chunks --durations-path .test_durations "
        "--store-durations | ledger=off map= core= nodeid= start="
    ]


def test_the_refresh_pass_runs_without_map_mode(tmp_path: Path) -> None:
    code, calls = _run(REFRESH, tmp_path)
    assert code == 0
    [call] = calls
    assert "map= core= nodeid= start=" in call
    assert not set(MAP_ENV) & set(REFRESH.get("env", {}))
    assert "map prepare" not in REFRESH["run"] and "CI_FLEET_MAP" not in REFRESH["run"]


def test_the_refresh_pass_splits_exactly_like_the_map_pass(tmp_path: Path) -> None:
    sub = {"map": tmp_path / "map", "refresh": tmp_path / "refresh"}
    for path in sub.values():
        path.mkdir()
    _, [mapped] = _run(SHARD, sub["map"], EVENT_NAME="schedule", SPLITS="6", GROUP="4")
    _, [refresh] = _run(REFRESH, sub["refresh"], SPLITS="6", GROUP="4")
    assert _flag_values(mapped) == _flag_values(refresh)
    assert _flag_values(refresh)["--splits"] == "6" and _flag_values(refresh)["--group"] == "4"
    assert "ci_fleet.selection.map_mode" in mapped
    assert "ci_fleet.selection.map_mode" not in refresh


def test_the_refresh_pass_exits_with_the_suite_s_code(tmp_path: Path) -> None:
    code, _ = _run(REFRESH, tmp_path, FAKE_UV_RC="3")
    assert code == 3


def test_the_refresh_step_wiring() -> None:
    assert REFRESH["if"] == "github.event_name == 'schedule'"
    assert REFRESH["continue-on-error"] is True
    assert REFRESH["shell"] == "bash"
    assert REFRESH["env"] == {
        "SPLITS": "${{ needs.coverage.outputs.splits }}",
        "GROUP": "${{ matrix.group }}",
        "CI_FLEET_LEDGER": "off",
    }
    assert "${{" not in REFRESH["run"]
    assert "--junit-xml" not in REFRESH["run"]
    assert "uv run --no-sync" in REFRESH["run"]


def test_the_refresh_runs_exactly_when_the_cache_is_saved() -> None:
    save = find_step(WF, "Tests", "Save test durations")
    assert save["if"].startswith(REFRESH["if"])
    assert "inputs.map" not in REFRESH["if"]


def test_the_refresh_runs_after_the_map_pass_and_before_the_durations_upload() -> None:
    names = [s.get("name") for s in JOBS["tests-shard"]["steps"]]
    assert names.index("Run test shard") < names.index("Refresh test durations")
    assert names.index("Refresh test durations") < names.index("Upload durations")
    upload = find_step(WF, "tests-shard", "Upload durations")
    assert upload["with"]["path"] == ".test_durations"
