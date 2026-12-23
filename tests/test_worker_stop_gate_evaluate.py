from __future__ import annotations

import subprocess

from _worker_stop_gate_fixtures import (
    _git_output,
    _run_git,
    _set_origin_main,
    gate as gate,
    repo as repo,
)


def test_evaluate_fast_path_no_diff_skips_ruff_and_tests(gate, repo, monkeypatch):
    def _boom(*_args, **_kwargs):
        raise AssertionError("ruff/pytest must not run when there is no diff")

    monkeypatch.setattr(gate, "_run_ruff", _boom)
    monkeypatch.setattr(gate, "_run_targeted_tests", _boom)

    result = gate._evaluate(repo)

    assert result.block is False


def test_evaluate_blocks_on_ruff_check_failure(gate, repo, monkeypatch):
    (repo / "dirty.py").write_text("x", encoding="utf-8")

    def _fake_run(cmd, *, cwd, timeout):
        del cwd, timeout
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=" M dirty.py\n", stderr="")
        if "check" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="E501 line too long\n", stderr="")
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(gate, "_run", _fake_run)

    result = gate._evaluate(repo)

    assert result.block is True
    assert "ruff check failed" in result.reason


def test_evaluate_blocks_on_ruff_format_failure(gate, repo, monkeypatch):
    (repo / "dirty.py").write_text("x", encoding="utf-8")

    def _fake_run(cmd, *, cwd, timeout):
        del cwd, timeout
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=" M dirty.py\n", stderr="")
        if "check" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "format" in cmd:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="would reformat dirty.py\n", stderr=""
            )
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(gate, "_run", _fake_run)

    result = gate._evaluate(repo)

    assert result.block is True
    assert "ruff format --check failed" in result.reason


def test_evaluate_blocks_on_targeted_test_failure(gate, repo, monkeypatch):
    (repo / "tests").mkdir()
    (repo / "tests" / "test_something.py").write_text(
        "def test_x():\n    assert False\n", encoding="utf-8"
    )

    def _fake_run(cmd, *, cwd, timeout, env=None):
        del cwd, timeout, env
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="?? tests/test_something.py\n", stderr=""
            )
        if "-c" in cmd:
            anchored = repo / "src" / "charlie_work" / "__init__.py"
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{anchored}\n", stderr="")
        if "ruff" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "pytest" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="1 failed\n", stderr="")
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(gate, "_run", _fake_run)

    result = gate._evaluate(repo)

    assert result.block is True
    assert "tests/test_something.py" in result.reason


def test_run_targeted_tests_skips_pytest_when_no_targets(gate, repo, monkeypatch):
    def _boom(*_args, **_kwargs):
        raise AssertionError("pytest must not run with an empty target set")

    monkeypatch.setattr(gate, "_run", _boom)

    result = gate._run_targeted_tests(repo, ())

    assert result.block is False


def test_run_ruff_skips_subprocess_entirely_when_py_files_empty(gate, repo, monkeypatch):
    def _boom(*_args, **_kwargs):
        raise AssertionError("ruff must not run with an empty py_files scope")

    monkeypatch.setattr(gate, "_run", _boom)

    result = gate._run_ruff(repo, ())

    assert result.block is False


def test_evaluate_skips_ruff_subprocess_when_changed_set_has_no_py_files(gate, repo, monkeypatch):
    (repo / "notes.txt").write_text("hello\n", encoding="utf-8")

    def _fake_run(cmd, *, cwd, timeout):
        del cwd, timeout
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="?? notes.txt\n", stderr="")
        raise AssertionError(f"unexpected command {cmd} -- notes.txt is not a .py file")

    monkeypatch.setattr(gate, "_run", _fake_run)

    result = gate._evaluate(repo)

    assert result.block is False


def test_evaluate_scopes_ruff_to_explicit_changed_files_not_whole_tree(gate, repo, monkeypatch):
    (repo / "session_file.py").write_text("x = 1\n", encoding="utf-8")
    captured: list[list[str]] = []

    def _fake_run(cmd, *, cwd, timeout):
        del cwd, timeout
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=" M session_file.py\n", stderr="")
        if "ruff" in cmd:
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(gate, "_run", _fake_run)

    result = gate._evaluate(repo)

    assert result.block is False
    assert captured, "ruff must still run when there is a tracked-modified .py file in scope"
    for cmd in captured:
        assert "." not in cmd, f"ruff invoked with whole-tree scope: {cmd}"
        assert "session_file.py" in cmd


def test_evaluate_excludes_untracked_py_from_ruff_scope(gate, repo, monkeypatch):
    (repo / "debris.py").write_text("x  =  1\n", encoding="utf-8")

    def _fake_run(cmd, *, cwd, timeout):
        del cwd, timeout
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="?? debris.py\n", stderr="")
        if "ruff" in cmd:
            raise AssertionError(f"ruff must not run on untracked debris.py (#1306), got: {cmd}")
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(gate, "_run", _fake_run)

    result = gate._evaluate(repo)

    assert result.block is False


def test_evaluate_excludes_untracked_py_from_ruff_but_keeps_tracked_modified(
    gate, repo, monkeypatch
):
    (repo / "debris.py").write_text("x  =  1\n", encoding="utf-8")
    (repo / "session.py").write_text("x = 1\n", encoding="utf-8")
    captured: list[list[str]] = []

    def _fake_run(cmd, *, cwd, timeout):
        del cwd, timeout
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="?? debris.py\n M session.py\n",
                stderr="",
            )
        if "ruff" in cmd:
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(gate, "_run", _fake_run)

    result = gate._evaluate(repo)

    assert result.block is False
    assert captured, "ruff must run on the tracked-modified session.py"
    for cmd in captured:
        assert "session.py" in cmd
        assert "debris.py" not in cmd, f"ruff must not include untracked debris.py: {cmd}"


def test_evaluate_still_targets_untracked_test_files(gate, repo, monkeypatch):
    (repo / "tests").mkdir()
    (repo / "tests" / "test_new.py").write_text(
        "def test_x():\n    assert True\n", encoding="utf-8"
    )
    captured_pytest: list[list[str]] = []

    def _fake_run(cmd, *, cwd, timeout, env=None):
        del cwd, timeout, env
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="?? tests/test_new.py\n", stderr="")
        if "-c" in cmd:
            anchored = repo / "src" / "charlie_work" / "__init__.py"
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{anchored}\n", stderr="")
        if "ruff" in cmd:
            raise AssertionError("ruff must not run on untracked test file (#1306)")
        if "pytest" in cmd:
            captured_pytest.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="1 passed\n", stderr="")
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(gate, "_run", _fake_run)

    result = gate._evaluate(repo)

    assert result.block is False
    assert captured_pytest, (
        "pytest must be invoked on the untracked test file -- a passing "
        "result with no pytest call means targeting silently regressed"
    )
    assert any("tests/test_new.py" in cmd for cmd in captured_pytest), (
        f"pytest must target tests/test_new.py; got {captured_pytest}"
    )


def test_evaluate_untracked_src_with_emit_site_still_triggers_w4(gate, repo, monkeypatch):
    src_dir = repo / "src" / "charlie_work"
    src_dir.mkdir(parents=True)
    (src_dir / "new_emit.py").write_text(
        "def f():\n    log_event(state_path, 'k', {})\n", encoding="utf-8"
    )

    def _fake_run(cmd, *, cwd, timeout, env=None):
        del cwd, timeout, env
        if cmd[:2] == ["git", "symbolic-ref"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "status" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="?? src/charlie_work/new_emit.py\n",
                stderr="",
            )
        if "-c" in cmd:
            anchored = repo / "src" / "charlie_work" / "__init__.py"
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{anchored}\n", stderr="")
        if "ruff" in cmd:
            raise AssertionError("ruff must not run on untracked src file (#1306)")
        if "pytest" in cmd:
            assert gate.INSTRUMENTATION_TEST_PATH in cmd, (
                f"W4 must target {gate.INSTRUMENTATION_TEST_PATH} for untracked emit-site file: {cmd}"
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="1 passed\n", stderr="")
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(gate, "_run", _fake_run)

    result = gate._evaluate(repo)

    assert result.block is False


def test_evaluate_fast_path_when_only_change_predates_the_branch_base(gate, repo, monkeypatch):
    (repo / "messy.py").write_text("x  =  1\n", encoding="utf-8")
    _run_git(["add", "messy.py"], cwd=repo)
    _run_git(["commit", "-m", "chore: pre-existing messy file"], cwd=repo)
    _set_origin_main(repo, _git_output(["rev-parse", "HEAD"], repo))

    def _boom(*_args, **_kwargs):
        raise AssertionError("ruff must not run -- messy.py predates the branch base")

    monkeypatch.setattr(gate, "_run_ruff", _boom)

    result = gate._evaluate(repo)

    assert result.block is False
