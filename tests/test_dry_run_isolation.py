from __future__ import annotations

import ast
import logging
from pathlib import Path
from typing import Any, Callable

import pytest
from _src_ast import parsed, source_files, source_text

from charlie_work.rescue_review import run_cross_family_review
from charlie_work.subprocess_runner import RunResult
from charlie_work import supervise
from charlie_work.supervise import SelfDeployResult, self_deploy

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "charlie_work"

DRY_RUN_REQUIRED_CALLEES = ("self_deploy", "observe_runner_pool")


def _make_fake_runner(
    responses: list[RunResult],
) -> tuple[Callable[..., RunResult], list[list[str]]]:
    commands: list[list[str]] = []

    def runner(command: list[str], *, cwd: Path, timeout_seconds: int) -> RunResult:
        commands.append(command)
        return responses.pop(0)

    return runner, commands


def test_self_deploy_dry_run_runs_no_mutating_command(tmp_path: Path) -> None:
    runner, commands = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "abc123\n", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner, dry_run=True)

    assert result.ok is True
    assert result.pulled is False
    assert result.changed is False
    assert result.synced is False
    assert commands == [
        ["git", "rev-parse", "HEAD"],
        ["git", "rev-parse", "origin/main"],
    ]
    assert not any("pull" in command for command in commands)
    assert not any(command[0] == "uv" for command in commands)


def test_self_deploy_dry_run_reports_the_pending_fast_forward(tmp_path: Path) -> None:
    runner, _commands = _make_fake_runner(
        [
            RunResult(0, "aaaaaaaaaaaa1\n", ""),
            RunResult(0, "bbbbbbbbbbbb2\n", ""),
            RunResult(1, "", ""),
            RunResult(0, "pyproject.toml\nsrc/foo.py\n", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner, dry_run=True)

    assert result.ok is True
    assert result.pulled is False
    assert result.from_sha == "aaaaaaaaaaaa1"
    assert result.to_sha == "bbbbbbbbbbbb2"
    assert "would fast-forward" in result.message
    assert "uv sync" in result.message


def test_self_deploy_dry_run_reports_when_nothing_is_pending(tmp_path: Path) -> None:
    runner, _commands = _make_fake_runner(
        [
            RunResult(0, "same111\n", ""),
            RunResult(0, "same111\n", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner, dry_run=True)

    assert result.ok is True
    assert "no fast-forward pending" in result.message
    assert "uv sync" not in result.message


def test_self_deploy_dry_run_does_not_touch_the_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, autospec
) -> None:
    def boom(_repo_root: Path) -> Any:
        raise AssertionError("_check_venv must not run under dry_run")

    autospec(monkeypatch, supervise, "_check_venv", side_effect=boom)
    runner, _commands = _make_fake_runner(
        [
            RunResult(0, "abc\n", ""),
            RunResult(0, "abc\n", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner, dry_run=True)

    assert result.ok is True, result.error


def test_self_deploy_without_dry_run_still_pulls(tmp_path: Path) -> None:
    runner, commands = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "abc123\n", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner, dry_run=False)

    assert result.pulled is True
    assert ["git", "fetch", "origin", "main"] in commands


def test_self_deploy_dry_run_marks_the_result_as_previewed(tmp_path: Path) -> None:
    runner, _commands = _make_fake_runner(
        [
            RunResult(0, "abc\n", ""),
            RunResult(0, "abc\n", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner, dry_run=True)

    assert result.previewed is True
    assert result.message, "a preview with no message prints an empty line"


def test_self_deploy_real_run_is_not_marked_previewed(tmp_path: Path) -> None:
    runner, _commands = _make_fake_runner(
        [
            RunResult(0, "abc123\n", ""),
            RunResult(0, "", ""),
            RunResult(0, "abc123\n", ""),
        ]
    )

    result = self_deploy(tmp_path, run_command=runner, dry_run=False)

    assert result.previewed is False


@pytest.mark.parametrize(
    ("responses", "label"),
    [
        ([RunResult(1, "", "fatal: not a git repository")], "HEAD"),
        (
            [RunResult(0, "abc123\n", ""), RunResult(1, "", "fatal: bad revision")],
            "origin/main",
        ),
    ],
)
def test_self_deploy_preview_read_failure_is_not_alertable(
    tmp_path: Path, responses: list[RunResult], label: str
) -> None:
    runner, _commands = _make_fake_runner(responses)

    result = self_deploy(tmp_path, run_command=runner, dry_run=True)

    assert result.ok is False, f"the {label} read was supposed to fail"
    assert result.previewed is True, "a preview failure is still a preview"
    assert result.alertable is False, "a preview must never raise a durable alert"


def test_real_self_deploy_failure_is_alertable() -> None:
    genuine = SelfDeployResult(
        ok=False,
        pulled=False,
        changed=False,
        synced=False,
        error="fatal: Not possible to fast-forward, aborting.",
        previewed=False,
    )

    assert genuine.alertable is True


def test_successful_preview_is_not_alertable() -> None:
    assert (
        SelfDeployResult(
            ok=True, pulled=False, changed=False, synced=False, previewed=True
        ).alertable
        is False
    )


def _cross_family_kwargs(tmp_path: Path) -> dict[str, Any]:
    return {
        "model": "some-model",
        "command": ["some-cli", "--prompt", "{prompt_path}"],
        "repo_root": tmp_path,
        "prompt_text": "review this",
        "prompt_path": tmp_path / "prompt.md",
        "report_path": tmp_path / "report.md",
        "timeout_seconds": 30,
    }


def _exploding_runner(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("dry_run must not spawn the cross-family subprocess")


def test_cross_family_dry_run_does_not_clobber_an_existing_report(tmp_path: Path) -> None:
    kwargs = _cross_family_kwargs(tmp_path)
    report_path = kwargs["report_path"]
    real_report = "# Cross-family adversarial review\n\nVERDICT: request_changes\n"
    report_path.write_text(real_report, encoding="utf-8")

    result = run_cross_family_review(**kwargs, dry_run=True, runner=_exploding_runner)

    assert report_path.read_text(encoding="utf-8") == real_report
    assert "DRY-RUN" in (result.error or "")


def test_cross_family_dry_run_creates_no_files(tmp_path: Path) -> None:
    kwargs = _cross_family_kwargs(tmp_path)

    result = run_cross_family_review(**kwargs, dry_run=True, runner=_exploding_runner)

    assert not kwargs["report_path"].exists()
    assert not kwargs["prompt_path"].exists()
    assert result.ok is False, "the ok=False dry-run contract is relied on by callers"


def _valid_stale_report(head_sha: str) -> str:
    return (
        "# Cross-family adversarial review — `some-model`\n\n"
        f"<!-- PR head SHA: {head_sha} -->\n\n"
        "---\n\n"
        "**MAJOR** the retry loop drops the last error.\n"
    )


def _osfail_runner(*_args: Any, **_kwargs: Any) -> Any:
    raise OSError("no such binary")


def test_cross_family_staleness_check_tolerates_a_missing_head(tmp_path: Path) -> None:
    kwargs = _cross_family_kwargs(tmp_path)
    kwargs["report_path"].write_text(_valid_stale_report("abcdef1234567890"), encoding="utf-8")

    result = run_cross_family_review(**kwargs, head_ref_oid=None, runner=_osfail_runner)

    assert result.ok is False
    assert "failed to start" in (result.error or ""), (
        "expected to reach the runner; a different error means the staleness block "
        "diverted us and this test is no longer pinning the None-head path"
    )


def test_cross_family_staleness_still_warns_when_both_heads_are_known(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    kwargs = _cross_family_kwargs(tmp_path)
    kwargs["report_path"].write_text(_valid_stale_report("aaaaaaaaaaaa1111"), encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        run_cross_family_review(**kwargs, head_ref_oid="bbbbbbbbbbbb2222", runner=_osfail_runner)

    assert "staleness detected" in caplog.text, caplog.text


def _is_accepted_dry_run_value(value: ast.expr) -> bool:
    if isinstance(value, ast.Name) and value.id == "dry_run":
        return True
    if isinstance(value, ast.Attribute) and value.attr == "dry_run":
        return True
    return False


def _classify_dry_run_keyword(node: ast.Call) -> str:
    kw = next((k for k in node.keywords if k.arg == "dry_run"), None)
    if kw is None:
        return "missing"
    return "threads" if _is_accepted_dry_run_value(kw.value) else "literal"


def _callee_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _call_sites(callee: str) -> list[tuple[str, int, str]]:
    sites: list[tuple[str, int, str]] = []
    for path in source_files(SRC_ROOT):
        if callee not in source_text(path):
            continue
        tree = parsed(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _callee_name(node) != callee:
                continue
            sites.append((path.name, node.lineno, _classify_dry_run_keyword(node)))
    return sites


def _classify_calls_in_source(source: str, callee: str) -> list[str]:
    tree = ast.parse(source)
    return [
        _classify_dry_run_keyword(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _callee_name(node) == callee
    ]


@pytest.mark.parametrize("callee", DRY_RUN_REQUIRED_CALLEES)
def test_every_production_call_site_threads_dry_run(callee: str) -> None:
    sites = _call_sites(callee)

    assert sites, f"no call sites found for {callee!r}; the guard would pass vacuously"

    offenders = [
        f"{name}:{lineno} ({status})" for name, lineno, status in sites if status != "threads"
    ]
    assert not offenders, (
        f"{callee} called without a threading dry_run at: {', '.join(offenders)}. "
        "These paths mutate state outside the process, so a preview that reaches them "
        "is not a preview. Thread the flag through (dry_run=dry_run or a *.dry_run "
        "attribute read) -- a hardcoded True/False literal discards the operator's "
        "dry-run intent in both directions."
    )


@pytest.mark.parametrize(
    ("literal",),
    [("False",), ("True",)],
    ids=["dry_run=False", "dry_run=True"],
)
def test_dry_run_literal_fails_the_guard(literal: str) -> None:
    source = f"def f(dry_run):\n    self_deploy(repo, dry_run={literal})\n"
    statuses = _classify_calls_in_source(source, "self_deploy")
    assert statuses == ["literal"], (
        f"expected the hardcoded {literal} to be classified as a non-threading "
        f"literal offender; got {statuses!r}"
    )


def test_dry_run_name_threading_passes_the_guard() -> None:
    source = "def f(dry_run):\n    self_deploy(repo, dry_run=dry_run)\n"
    statuses = _classify_calls_in_source(source, "self_deploy")
    assert statuses == ["threads"], statuses


@pytest.mark.parametrize(
    ("expr",),
    [("args.dry_run",), ("self.gh.dry_run",), ("config.dry_run",), ("write_gate.dry_run",)],
    ids=["args.dry_run", "self.gh.dry_run", "config.dry_run", "write_gate.dry_run"],
)
def test_dry_run_attribute_threading_passes_the_guard(expr: str) -> None:
    source = f"def f():\n    self_deploy(repo, dry_run={expr})\n"
    statuses = _classify_calls_in_source(source, "self_deploy")
    assert statuses == ["threads"], statuses


def test_dry_run_missing_is_still_an_offender() -> None:
    source = "def f():\n    self_deploy(repo)\n"
    statuses = _classify_calls_in_source(source, "self_deploy")
    assert statuses == ["missing"], statuses
