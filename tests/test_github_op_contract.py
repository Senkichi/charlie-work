"""Contract tests for named GitHub operations and their test scaffolding."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from _fake_transport import FakeAdapter, make_github, ok
from _fakes_github import FakeGitHub
from _fakes_github_ops import NamedOpsFake, OpScript, op_failed, op_ok
from _github_op_conventions import OP_CONVENTIONS, check_convention

from charlie_work.github import GitHubError, GitHubLike
from charlie_work.github_transport import Response
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.local_no_remote import NO_REMOTE, no_remote_result
from charlie_work.pass_deadline import PassDeadlineExceeded


@pytest.mark.parametrize("backend", ["github", "local", "fake"], ids=["github", "local", "fake"])
def test_every_named_operation_keeps_its_convention(backend: str, tmp_path: Path) -> None:
    for op, row in OP_CONVENTIONS.items():
        if backend == "github":
            client, _, _ = make_github(
                tmp_path,
                http=FakeAdapter("http", [ok({"message": "Not Found"}, status=404)]),
                gh=FakeAdapter(
                    "gh",
                    [Response(0, (), "scripted failure", "gh", returncode=1)],
                    token="tok-1",
                ),
            )
        elif backend == "local":
            client = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path / "issues")
        else:
            client = FakeGitHub()
            answer = {
                "value": op_failed("scripted failure"),
                "none": None,
                "rows": GitHubError("scripted failure"),
            }[row.convention]
            client.ops.answer(op, answer)
        check_convention(
            op,
            row.convention,
            lambda: getattr(client, op)(*row.args, **dict(row.kwargs)),
        )


def test_conventions_rows_name_githublike_members() -> None:
    for op in OP_CONVENTIONS:
        assert op in GitHubLike.__protocol_attrs__


def test_convention_checker_rejects_stale_double_answers() -> None:
    for convention, answer in [
        ("value", MagicMock()),
        ("value", None),
        ("rows", MagicMock()),
        ("rows", None),
    ]:
        with pytest.raises(AssertionError, match="stale double") as excinfo:
            check_convention("sample_op", convention, lambda answer=answer: answer)
        assert "sample_op" in str(excinfo.value)

    for convention, answer in [("value", op_ok()), ("rows", []), ("none", MagicMock())]:
        with pytest.raises(AssertionError) as excinfo:
            check_convention("sample_op", convention, lambda answer=answer: answer)
        assert "sample_op" in str(excinfo.value)


def test_convention_checker_accepts_each_declared_failure() -> None:
    check_convention("value_op", "value", lambda: op_failed("x"))
    check_convention("none_op", "none", lambda: None)

    def rows_call() -> object:
        raise GitHubError("x")

    check_convention("rows_op", "rows", rows_call)


def test_convention_checker_lets_pass_deadline_exceeded_propagate() -> None:
    for convention in ["value", "none", "rows"]:

        def call() -> object:
            raise PassDeadlineExceeded()

        with pytest.raises(PassDeadlineExceeded):
            check_convention("deadline_op", convention, call)


def test_op_script_serves_answers_in_order_and_repeats_the_last() -> None:
    script = OpScript()
    script.answer("operation", "first", "second")

    assert script.resolve("operation", (), {}, lambda: "default") == "first"
    assert script.resolve("operation", (), {}, lambda: "default") == "second"
    assert script.resolve("operation", (), {}, lambda: "default") == "second"
    assert script.resolve("operation", (), {}, lambda: "default") == "second"


def test_op_script_raises_a_scripted_exception_and_records_calls() -> None:
    script = OpScript()
    assert script.resolve("unscripted", ("a",), {"flag": True}, lambda: "default") == "default"
    assert script.calls_to("unscripted") == [(("a",), {"flag": True})]

    error = ValueError("boom")
    script.answer("operation", error)
    with pytest.raises(ValueError) as excinfo:
        script.resolve("operation", (1, 2), {"flag": False}, lambda: "default")
    assert excinfo.value is error
    assert script.calls_to("operation") == [((1, 2), {"flag": False})]


def test_named_ops_fake_builds_its_script_lazily() -> None:
    class BareInitFake(NamedOpsFake):
        def __init__(self) -> None:
            pass

    fake = BareInitFake()
    assert isinstance(fake.ops, OpScript)
    assert fake.ops is fake.ops


def test_no_remote_answers_match_local_file_github_run(tmp_path: Path) -> None:
    local = LocalFileGitHub(repo_root=tmp_path, issues_dir=tmp_path / "issues")

    assert not hasattr(local, "run")
    assert local.ci_fleet_client().run([], allow_failure=True) == no_remote_result()
    with pytest.raises(GitHubError) as excinfo:
        local.ci_fleet_client().run(["api", "x"])
    assert str(excinfo.value) == f"{NO_REMOTE} (gh api x)"
    assert local.pr_close(1) == no_remote_result()
