from __future__ import annotations

from pathlib import Path
from charlie_work.config import (
    AutoMergeConfig,
    RescueConfig,
    ReviewDispatchConfig,
    RuntimeConfig,
)
from charlie_work.doctor import (
    _check_name_match_kind,
    _tolerance_match_base_names,
    run_doctor,
    workflow_job_matrix_flags,
    workflow_job_names,
)
from charlie_work.paths import runtime_paths
from _doctor_fixtures import (
    FakeDoctorGitHub,
    _config,
    _write_workflow,
    _write_workflow_named,
)


def test_workflow_job_names_prefers_name_over_id(tmp_path: Path) -> None:
    _write_workflow(
        tmp_path,
        "name: CI\njobs:\n  test:\n    name: Tests passed\n    runs-on: ubuntu-latest\n"
        "  lint:\n    runs-on: ubuntu-latest\n",
    )

    names = workflow_job_names(tmp_path)

    assert names == {"Tests passed", "lint"}


def test_workflow_job_names_empty_without_workflows(tmp_path: Path) -> None:
    assert workflow_job_names(tmp_path) == set()


def test_check_name_match_kind_classifies_exact_tolerance_and_none() -> None:
    assert _check_name_match_kind("Tests passed", {"Tests passed"}) == "exact"
    assert _check_name_match_kind("Test (windows-latest)", {"Test"}) == "tolerance"
    assert _check_name_match_kind("Test", {"Test (windows-latest)"}) == "tolerance"
    assert _check_name_match_kind("caller", {"caller / callee"}) == "tolerance"
    assert _check_name_match_kind("Pre-commit", {"Tests passed", "lint"}) is None


def test_workflow_job_matrix_flags_scoped_per_job(tmp_path: Path) -> None:
    _write_workflow_named(
        tmp_path,
        "plain.yml",
        "name: Plain\njobs:\n  plain:\n    name: Plain job\n    runs-on: ubuntu-latest\n",
    )
    _write_workflow_named(
        tmp_path,
        "matrix.yml",
        "name: Matrix\njobs:\n  mx:\n    name: Matrix job\n    runs-on: ubuntu-latest\n"
        "    strategy:\n      matrix:\n        os: [ubuntu-latest, windows-latest]\n",
    )

    flags = workflow_job_matrix_flags(tmp_path)

    assert flags == {"Plain job": False, "Matrix job": True}
    assert any(flags.values()) is True


def test_workflow_job_matrix_flags_empty_without_workflows(tmp_path: Path) -> None:
    assert workflow_job_matrix_flags(tmp_path) == {}


def test_tolerance_match_base_names_returns_matched_jobs() -> None:
    assert _tolerance_match_base_names("Tests (windows-latest)", {"Tests"}) == ["Tests"]
    assert _tolerance_match_base_names("Tests", {"Tests (windows-latest)"}) == [
        "Tests (windows-latest)"
    ]
    assert _tolerance_match_base_names("caller", {"caller / callee"}) == ["caller / callee"]
    assert _tolerance_match_base_names("Tests passed", {"Tests"}) == []


def test_doctor_flags_mismatched_required_check(tmp_path: Path) -> None:
    _write_workflow(tmp_path, "jobs:\n  test:\n    name: Test\n    runs-on: ubuntu-latest\n")
    config = _config(auto_merge=AutoMergeConfig(required_checks=("Tests passed", "Test")))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {check.name: check for check in checks}
    assert by_name["check name: Test"].ok is True
    assert by_name["check name: Tests passed"].ok is False
    assert ok is False


def test_doctor_flags_tolerance_only_match_when_no_matrix(tmp_path: Path) -> None:
    _write_workflow(tmp_path, "jobs:\n  test:\n    name: Tests\n    runs-on: ubuntu-latest\n")
    config = _config(auto_merge=AutoMergeConfig(required_checks=("Tests (windows-latest)",)))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {check.name: check for check in checks}
    check = by_name["check name: Tests (windows-latest)"]
    assert check.ok is False
    assert "matrix-suffix tolerance" in check.detail
    assert "no strategy.matrix" in check.detail
    assert ok is False


def test_doctor_passes_tolerance_match_when_matrix_exists(tmp_path: Path) -> None:
    _write_workflow(
        tmp_path,
        "jobs:\n  test:\n    name: Tests\n    runs-on: ubuntu-latest\n"
        "    strategy:\n"
        "      matrix:\n"
        "        os: [ubuntu-latest, windows-latest]\n",
    )
    config = _config(auto_merge=AutoMergeConfig(required_checks=("Tests (windows-latest)",)))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {check.name: check for check in checks}
    check = by_name["check name: Tests (windows-latest)"]
    assert check.ok is True
    assert "matrix-suffix tolerance" in check.detail
    assert "strategy.matrix" in check.detail


def test_doctor_flags_tolerance_match_when_matrix_is_in_a_sibling_workflow(tmp_path: Path) -> None:
    _write_workflow_named(
        tmp_path,
        "plain.yml",
        "name: Plain\njobs:\n  test:\n    name: Tests\n    runs-on: ubuntu-latest\n",
    )
    _write_workflow_named(
        tmp_path,
        "matrix.yml",
        "name: Matrix\njobs:\n  build:\n    name: Build (matrix)\n    runs-on: ubuntu-latest\n"
        "    strategy:\n      matrix:\n        os: [ubuntu-latest, windows-latest]\n",
    )
    config = _config(
        auto_merge=AutoMergeConfig(
            required_checks=("Tests (windows-latest)", "Build (matrix) (ubuntu-latest)")
        )
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {check.name: check for check in checks}
    plain_check = by_name["check name: Tests (windows-latest)"]
    assert plain_check.ok is False
    assert "matrix-suffix tolerance" in plain_check.detail
    assert "no strategy.matrix" in plain_check.detail
    matrix_check = by_name["check name: Build (matrix) (ubuntu-latest)"]
    assert matrix_check.ok is True
    assert "matrix-suffix tolerance" in matrix_check.detail
    assert "strategy.matrix" in matrix_check.detail
    assert ok is False


def test_doctor_flags_empty_required_checks_with_auto_merge(tmp_path: Path) -> None:
    config = _config()
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {check.name: check for check in checks}
    assert by_name["required checks configured"].ok is False
    assert ok is False


def test_doctor_flags_missing_labels_as_bootstrap_hint(tmp_path: Path) -> None:
    config = _config(auto_merge=AutoMergeConfig(required_checks=(), enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=["automated-ready"])

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {check.name: check for check in checks}
    assert by_name["github labels"].ok is False
    assert "bootstrap-labels" in by_name["github labels"].detail


def test_doctor_missing_config_is_warning_not_blocking(tmp_path: Path) -> None:
    config = _config(auto_merge=AutoMergeConfig(required_checks=(), enabled=False))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    ok, checks = run_doctor(tmp_path, paths, config, None, gh)

    by_name = {check.name: check for check in checks}
    assert by_name["config file"].ok is False
    assert by_name["config file"].severity == "warning"
    assert ok is True


def test_doctor_flags_missing_prompts_dir_and_template(tmp_path: Path) -> None:
    config = _config(runtime=RuntimeConfig(prompts_dir="nope-prompts"))
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {check.name: check for check in checks}
    assert by_name["prompts dir"].ok is False
    assert by_name["worker template: worker.md"].ok is True


def test_doctor_flags_no_automated_review_to_verdict_path(tmp_path: Path) -> None:
    config = _config(
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
        review_dispatch=ReviewDispatchConfig(enabled=False),
    )
    assert config.review_dispatch.enabled is False
    assert config.rescue.enabled is False
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {check.name: check for check in checks}
    check = by_name["review-to-verdict path"]
    assert check.ok is False
    assert check.severity == "error"
    assert "review_dispatch.enabled" in check.detail
    assert "rescue.enabled" in check.detail
    assert ok is False


def test_doctor_review_to_verdict_path_ok_when_rescue_enabled(tmp_path: Path) -> None:
    config = _config(
        auto_merge=AutoMergeConfig(required_checks=(), enabled=False),
        review_dispatch=ReviewDispatchConfig(enabled=False),
        rescue=RescueConfig(enabled=True),
    )
    paths = runtime_paths(tmp_path, config.runtime.state_dir)
    gh = FakeDoctorGitHub(labels=config.labels.all)

    ok, checks = run_doctor(tmp_path, paths, config, tmp_path / "c.yaml", gh)

    by_name = {check.name: check for check in checks}
    assert by_name["review-to-verdict path"].ok is True
    assert ok is True
