"""Unit contract for the shared adapter checkout launch phase."""

from __future__ import annotations

import inspect
import subprocess
from dataclasses import fields
from pathlib import Path
from typing import Any

import pytest
import _devin_shell_fixtures as devin_fixtures

import charlie_work.adapter_launch.checkout as checkout
from charlie_work import claude_code, devin_shell, launch_events
from charlie_work.attempt_refs import AttemptSnapshot
from charlie_work.adapter_launch import (
    CheckoutFailed,
    CheckoutOps,
    CheckoutPlan,
    CheckoutReady,
    ReviewCheckout,
    Teardown,
    WorkerCheckout,
    checkout_failure_from,
    decide_teardown,
    prepare_checkout,
    teardown_checkout,
)
from charlie_work.config import OrchestratorConfig
from charlie_work.review_checkouts import review_checkout_kwargs
from charlie_work.worktree import (
    WORKTREE_UNSAFE_KINDS,
    LiveWorkerRedispatchError,
    ReworkBranchConflictError,
    WorktreeForeignWriterError,
    WorktreeInfo,
    WorktreeProbeFailedError,
    WorktreeUnsafeError,
)

BRANCH = "agent/issue-41-x"
NUMBER = 41


def _failure_row(
    exc: BaseException,
    *,
    error: str,
    failure_kind: str | None = None,
    worktree_path: str = "",
    pid: int | None = None,
    process_start_time: float | None = None,
    inconclusive_probe_deferred_count: int = 0,
) -> tuple[BaseException, CheckoutFailed]:
    return exc, CheckoutFailed(
        error=error,
        failure_kind=failure_kind,
        worktree_path=worktree_path,
        pid=pid,
        process_start_time=process_start_time,
        inconclusive_probe_deferred_count=inconclusive_probe_deferred_count,
    )


def _failure_rows() -> list[tuple[str, BaseException, CheckoutFailed]]:
    rows: list[tuple[str, BaseException, CheckoutFailed]] = []

    probe = WorktreeProbeFailedError("index.lock busy")
    rows.append(
        (
            "probe_failed",
            *_failure_row(
                probe,
                error="worktree creation failed: index.lock busy",
                failure_kind="worktree_probe_failed",
            ),
        )
    )
    for kind in sorted(WORKTREE_UNSAFE_KINDS):
        unsafe = WorktreeUnsafeError("dirty", kind=kind)
        rows.append(
            (
                f"unsafe_{kind}",
                *_failure_row(
                    unsafe,
                    error="worktree creation failed: dirty",
                    failure_kind=kind,
                ),
            )
        )

    conflict = ReworkBranchConflictError(
        worktree_path=Path("wt"),
        branch=BRANCH,
        base_ref="origin/main",
        conflicted_paths=("a.py",),
    )
    rows.append(
        (
            "rework_conflict",
            *_failure_row(
                conflict,
                error=f"worktree creation failed: {conflict}",
                failure_kind="rework_branch_conflict",
            ),
        )
    )

    foreign = WorktreeForeignWriterError(worktree_path=Path("wt"), pid=11, session_id="s-1")
    rows.append(
        (
            "foreign_writer",
            *_failure_row(
                foreign,
                error=str(foreign),
                failure_kind="worktree_foreign_writer",
                worktree_path="wt",
                pid=11,
            ),
        )
    )

    live = LiveWorkerRedispatchError(
        issue_number=NUMBER,
        pid=12,
        process_start_time=3.5,
        probe_result="alive",
        inconclusive_probe_deferred_count=2,
    )
    rows.append(
        (
            "live_worker",
            *_failure_row(
                live,
                error="alive",
                failure_kind="live_worker_redispatch_averted",
                pid=12,
                process_start_time=3.5,
                inconclusive_probe_deferred_count=2,
            ),
        )
    )

    for name, exc, text in (
        ("oserror", OSError("disk gone"), "disk gone"),
        ("subprocess_error", subprocess.SubprocessError("git timed out"), "git timed out"),
        ("value_error", ValueError("bad base ref"), "bad base ref"),
        ("runtime_error", RuntimeError("git failed"), "git failed"),
    ):
        rows.append((name, *_failure_row(exc, error=f"worktree creation failed: {text}")))
    return rows


def _info(tmp_path: Path, *, foreign_adopted: bool = False) -> WorktreeInfo:
    return WorktreeInfo(
        path=tmp_path / "wt",
        branch=BRANCH,
        venv_junction=None,
        foreign_adopted=foreign_adopted,
    )


def _recording_ops(
    info: WorktreeInfo, *, raises: BaseException | None = None
) -> tuple[CheckoutOps, list[tuple[str, tuple[Any, ...], dict[str, Any]]]]:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def create_worktree(*args: Any, **kwargs: Any) -> WorktreeInfo:
        calls.append(("create_worktree", args, kwargs))
        if raises is not None:
            raise raises
        return info

    def create_review_checkout(*args: Any, **kwargs: Any) -> WorktreeInfo:
        calls.append(("create_review_checkout", args, kwargs))
        if raises is not None:
            raise raises
        return info

    def remove_worktree(*args: Any, **kwargs: Any) -> bool:
        calls.append(("remove_worktree", args, kwargs))
        return True

    def remove_review_checkout(*args: Any, **kwargs: Any) -> bool:
        calls.append(("remove_review_checkout", args, kwargs))
        return True

    return (
        CheckoutOps(
            create_worktree, create_review_checkout, remove_worktree, remove_review_checkout
        ),
        calls,
    )


def _worker_plan(tmp_path: Path, spec: WorkerCheckout | None = None) -> CheckoutPlan:
    return CheckoutPlan(
        repo_root=tmp_path / "repo",
        number=NUMBER,
        sessions_dir=tmp_path / "sessions",
        spec=spec or WorkerCheckout(BRANCH),
    )


@pytest.mark.parametrize(
    ("exc", "expected"),
    [(row[1], row[2]) for row in _failure_rows()],
    ids=[row[0] for row in _failure_rows()],
)
def test_checkout_failure_from_table(exc: BaseException, expected: CheckoutFailed) -> None:
    assert checkout_failure_from(exc) == expected


@pytest.mark.parametrize(
    ("spec", "foreign_adopted", "expected"),
    [
        pytest.param(
            ReviewCheckout("abc123"), False, Teardown.REMOVE_REVIEW_CHECKOUT, id="reviewer"
        ),
        pytest.param(
            ReviewCheckout("abc123"), True, Teardown.REMOVE_REVIEW_CHECKOUT, id="reviewer_foreign"
        ),
        pytest.param(
            WorkerCheckout(BRANCH), False, Teardown.REMOVE_WORKTREE_AND_BRANCH, id="worker_fresh"
        ),
        pytest.param(
            WorkerCheckout(BRANCH, rework=True),
            False,
            Teardown.REMOVE_WORKTREE_KEEP_BRANCH,
            id="worker_rework",
        ),
        pytest.param(
            WorkerCheckout(BRANCH), True, Teardown.LEAVE_FOREIGN, id="worker_foreign_fresh"
        ),
        pytest.param(
            WorkerCheckout(BRANCH, rework=True),
            True,
            Teardown.LEAVE_FOREIGN,
            id="worker_foreign_rework",
        ),
    ],
)
def test_decide_teardown_table(
    spec: WorkerCheckout | ReviewCheckout, foreign_adopted: bool, expected: Teardown
) -> None:
    assert decide_teardown(spec, foreign_adopted=foreign_adopted) is expected


def test_prepare_checkout_passes_exact_keywords(tmp_path: Path) -> None:
    info = _info(tmp_path)
    ops, calls = _recording_ops(info)
    repo_root = tmp_path / "repo"
    sessions_dir = tmp_path / "sessions"
    worktrees_dir = tmp_path / "worktrees"
    venv_source = tmp_path / "venv"
    materialize_dirs = ("materialized",)
    recovery = {"inconclusive_probe_deferred_count": 3}
    config = OrchestratorConfig()

    ready = prepare_checkout(
        CheckoutPlan(
            repo_root=repo_root,
            number=NUMBER,
            sessions_dir=sessions_dir,
            spec=WorkerCheckout(
                branch=BRANCH,
                worktrees_dir=worktrees_dir,
                venv_source=venv_source,
                materialize_dirs=materialize_dirs,
                rework=True,
                recovery=recovery,
                base_ref="origin/main",
                config=config,
            ),
        ),
        ops,
    )

    assert isinstance(ready, CheckoutReady)
    assert calls == [
        (
            "create_worktree",
            (repo_root, BRANCH),
            {
                "worktrees_dir": worktrees_dir,
                "venv_source": venv_source,
                "materialize_dirs": materialize_dirs,
                "rework": True,
                "recovery": recovery,
                "base_ref": "origin/main",
                "issue_number": NUMBER,
                "config": config,
                "sessions_dir": sessions_dir,
            },
        )
    ]

    for review_checkouts, legacy_review_checkouts in (
        (None, None),
        (tmp_path / "review-checkouts", tmp_path / "legacy-review-checkouts"),
    ):
        calls.clear()
        ready = prepare_checkout(
            CheckoutPlan(
                repo_root=repo_root,
                number=NUMBER,
                sessions_dir=sessions_dir,
                spec=ReviewCheckout("abc123", review_checkouts, legacy_review_checkouts),
            ),
            ops,
        )
        assert isinstance(ready, CheckoutReady)
        assert calls == [
            (
                "create_review_checkout",
                (repo_root, NUMBER, "abc123"),
                {
                    "reviews_dir": sessions_dir,
                    **review_checkout_kwargs(
                        sessions_dir, review_checkouts, legacy_review_checkouts
                    ),
                },
            )
        ]


def test_prepare_checkout_catch_boundary(tmp_path: Path) -> None:
    for exc in (
        OSError("disk gone"),
        subprocess.SubprocessError("git timed out"),
        ValueError("bad base ref"),
        RuntimeError("git failed"),
    ):
        ops, calls = _recording_ops(_info(tmp_path), raises=exc)
        prepared = prepare_checkout(_worker_plan(tmp_path), ops)
        assert prepared == checkout_failure_from(exc)
        assert [call for call in calls if call[0].startswith("remove_")] == []

    for exc in (TypeError("boom"), KeyError("missing")):
        ops, _calls = _recording_ops(_info(tmp_path), raises=exc)
        with pytest.raises(type(exc)):
            prepare_checkout(_worker_plan(tmp_path), ops)

    ops, calls = _recording_ops(_info(tmp_path), raises=AssertionError("creator reached"))
    plan = CheckoutPlan(
        repo_root=tmp_path / "repo",
        number=NUMBER,
        sessions_dir=tmp_path / "sessions",
        spec=ReviewCheckout(""),
    )
    assert prepare_checkout(plan, ops) == CheckoutFailed(
        error=f"worktree creation failed: review launch requires head_sha for PR #{NUMBER}"
    )
    assert calls == []


@pytest.mark.parametrize(
    ("teardown", "spec", "expected"),
    [
        pytest.param(
            Teardown.REMOVE_REVIEW_CHECKOUT,
            ReviewCheckout(
                "abc123",
                Path("review-checkouts"),
                Path("legacy-review-checkouts"),
            ),
            (
                "remove_review_checkout",
                (Path("repo"), NUMBER),
                {
                    "reviews_dir": Path("sessions"),
                    "review_checkouts": Path("review-checkouts"),
                    "legacy_review_checkouts": Path("legacy-review-checkouts"),
                },
            ),
            id="remove_review_checkout",
        ),
        pytest.param(
            Teardown.LEAVE_FOREIGN, WorkerCheckout(BRANCH, rework=True), None, id="leave_foreign"
        ),
        pytest.param(
            Teardown.REMOVE_WORKTREE_AND_BRANCH,
            WorkerCheckout(BRANCH),
            (
                "remove_worktree",
                (Path("repo"), Path("wt")),
                {"force": True, "branch": BRANCH},
            ),
            id="remove_worktree_and_branch",
        ),
        pytest.param(
            Teardown.REMOVE_WORKTREE_KEEP_BRANCH,
            WorkerCheckout(BRANCH, rework=True),
            (
                "remove_worktree",
                (Path("repo"), Path("wt")),
                {"force": True, "branch": None},
            ),
            id="remove_worktree_keep_branch",
        ),
    ],
)
def test_teardown_checkout_runs_one_removal(
    teardown: Teardown,
    spec: WorkerCheckout | ReviewCheckout,
    expected: tuple[str, tuple[Any, ...], dict[str, Any]] | None,
) -> None:
    plan = CheckoutPlan(
        repo_root=Path("repo"),
        number=NUMBER,
        sessions_dir=Path("sessions"),
        spec=spec,
    )
    ready = CheckoutReady(
        plan,
        WorktreeInfo(path=Path("wt"), branch=BRANCH, venv_junction=None),
        teardown,
    )
    ops, calls = _recording_ops(ready.worktree)

    teardown_checkout(ready, ops)

    assert calls == ([] if expected is None else [expected])


def test_checkout_failed_fields_are_record_fields() -> None:
    checkout_fields = {field.name for field in fields(CheckoutFailed)}
    record_fields = {field.name for field in fields(devin_shell.SessionRecord)}
    error_parameters = inspect.signature(claude_code._error_record).parameters

    for name in checkout_fields:
        assert name in record_fields
        assert name in error_parameters
        assert error_parameters[name].kind is inspect.Parameter.KEYWORD_ONLY


@pytest.mark.parametrize(
    "module",
    [pytest.param(claude_code, id="claude_code"), pytest.param(devin_shell, id="devin_shell")],
)
def test_patched_create_worktree_is_what_the_phase_calls(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, module: Any
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def sentinel(*args: Any, **kwargs: Any) -> WorktreeInfo:
        calls.append((args, kwargs))
        raise RuntimeError("sentinel")

    emitted: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    real_prepare_checkout = module.prepare_checkout
    phase_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def prepare_spy(*args: Any, **kwargs: Any) -> Any:
        phase_calls.append((args, kwargs))
        return real_prepare_checkout(*args, **kwargs)

    monkeypatch.setattr(module, "create_worktree", sentinel)
    monkeypatch.setattr(module, "prepare_checkout", prepare_spy)
    monkeypatch.setattr(
        launch_events,
        "emit_launch_failed",
        lambda *args, **kwargs: emitted.append((args, kwargs)),
    )
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    sessions_dir = tmp_path / "sessions"

    if module is claude_code:
        record = claude_code.launch_claude_worker(
            NUMBER,
            BRANCH,
            prompt_text="prompt",
            repo_root=repo_root,
            sessions_dir=sessions_dir,
        )
    else:
        prompt_path = tmp_path / "prompt.md"
        prompt_path.write_text("prompt", encoding="utf-8")
        record = devin_shell.launch_devin_session(
            NUMBER,
            BRANCH,
            prompt_path,
            repo_root=repo_root,
            sessions_dir=sessions_dir,
        )

    assert len(phase_calls) == 1
    assert len(calls) == 1
    assert record.error == "worktree creation failed: sentinel"


@pytest.mark.parametrize(
    ("sidecar_bytes", "recovery", "expected_recovery", "reader_must_not_run"),
    [
        pytest.param(
            b'{"inconclusive_probe_deferred_count": 3}',
            {"worker_pid": 999},
            {"worker_pid": 999, "inconclusive_probe_deferred_count": 3},
            False,
            id="sidecar_count_seeds",
        ),
        pytest.param(
            b'{"inconclusive_probe_deferred_count": 3}',
            {"worker_pid": 999, "inconclusive_probe_deferred_count": 7},
            {"worker_pid": 999, "inconclusive_probe_deferred_count": 7},
            False,
            id="caller_value_wins",
        ),
        pytest.param(
            None,
            {"worker_pid": 999},
            {"worker_pid": 999, "inconclusive_probe_deferred_count": 0},
            False,
            id="missing_file_seeds_zero",
        ),
        pytest.param(
            b"\xff\xfe not utf-8 {",
            {"worker_pid": 999},
            {"worker_pid": 999, "inconclusive_probe_deferred_count": 0},
            False,
            id="undecodable_seeds_zero",
        ),
        pytest.param(
            b"[]",
            {"worker_pid": 999},
            {"worker_pid": 999, "inconclusive_probe_deferred_count": 0},
            False,
            id="non_dict_seeds_zero",
        ),
        pytest.param(
            b'{"inconclusive_probe_deferred_count": "x"}',
            {"worker_pid": 999},
            {"worker_pid": 999, "inconclusive_probe_deferred_count": 0},
            False,
            id="non_numeric_seeds_zero",
        ),
        pytest.param(None, None, None, True, id="no_recovery_reads_nothing"),
    ],
)
def test_prepare_checkout_seeds_recovery_counter(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sidecar_bytes: bytes | None,
    recovery: dict[str, Any] | None,
    expected_recovery: dict[str, Any] | None,
    reader_must_not_run: bool,
) -> None:
    prior_sidecar = tmp_path / "prior-sidecar.json"
    if sidecar_bytes is not None:
        prior_sidecar.write_bytes(sidecar_bytes)
    caller_recovery = None if recovery is None else dict(recovery)

    if reader_must_not_run:

        def forbidden_reader(path: Path) -> int:
            raise AssertionError(f"reader ran for {path}")

        monkeypatch.setattr(checkout, "_prior_inconclusive_count", forbidden_reader)

    ops, calls = _recording_ops(_info(tmp_path))
    ready = prepare_checkout(
        CheckoutPlan(
            repo_root=tmp_path / "repo",
            number=NUMBER,
            sessions_dir=tmp_path / "sessions",
            spec=WorkerCheckout(BRANCH, recovery=recovery, prior_sidecar=prior_sidecar),
        ),
        ops,
    )

    assert isinstance(ready, CheckoutReady)
    assert len(calls) == 1
    assert calls[0][2]["recovery"] == expected_recovery
    if recovery is None:
        assert calls[0][2]["recovery"] is None
    else:
        assert calls[0][2]["recovery"] is not recovery
        assert recovery == caller_recovery


@pytest.mark.parametrize(
    ("snapshot", "create_raises", "expected_merge_calls"),
    [
        pytest.param(
            AttemptSnapshot("refs/attempts/issue-41/attempt-1", "abc123", 2),
            None,
            1,
            id="snapshot_with_ref_merges",
        ),
        pytest.param(
            AttemptSnapshot(None, None, None),
            None,
            0,
            id="snapshot_without_ref_skips",
        ),
        pytest.param(None, None, 0, id="no_snapshot_skips"),
        pytest.param(
            AttemptSnapshot("refs/attempts/issue-41/attempt-1", "abc123", 2),
            RuntimeError("checkout failed"),
            0,
            id="checkout_failure_never_merges",
        ),
    ],
)
def test_prepare_checkout_merges_attempt_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    snapshot: AttemptSnapshot | None,
    create_raises: BaseException | None,
    expected_merge_calls: int,
) -> None:
    info = WorktreeInfo(
        path=tmp_path / "wt",
        branch=BRANCH,
        venv_junction=None,
        attempt_snapshot=snapshot,
    )
    ops, _calls = _recording_ops(info, raises=create_raises)
    merge_calls: list[tuple[Any, ...]] = []

    def record_merge(*args: Any) -> None:
        merge_calls.append(args)

    monkeypatch.setattr(checkout, "merge_attempt_snapshot", record_merge)
    sessions_dir = tmp_path / "sessions"

    prepared = prepare_checkout(
        CheckoutPlan(
            repo_root=tmp_path / "repo",
            number=NUMBER,
            sessions_dir=sessions_dir,
            spec=WorkerCheckout(BRANCH),
        ),
        ops,
    )

    if create_raises is None:
        assert isinstance(prepared, CheckoutReady)
    else:
        assert isinstance(prepared, CheckoutFailed)
    expected = [] if expected_merge_calls == 0 else [(sessions_dir, NUMBER, snapshot)]
    assert merge_calls == expected


def test_review_launch_reads_no_prior_sidecar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    reviews_dir = tmp_path / "reviews"
    prompt_path = tmp_path / "review-prompt.md"
    prompt_path.write_text("review the diff\n", encoding="utf-8")

    def fake_create_review_checkout(
        repo_root_arg: Path,
        pr_number: int,
        head_sha: str,
        *,
        reviews_dir: Path,
    ) -> WorktreeInfo:
        checkout_path = reviews_dir / f"pr-{pr_number}"
        checkout_path.mkdir(parents=True, exist_ok=True)
        return WorktreeInfo(path=checkout_path, branch=head_sha, venv_junction=None)

    def fake_remove_review_checkout(
        repo_root_arg: Path, pr_number: int, *, reviews_dir: Path
    ) -> bool:
        return True

    def forbidden_reader(path: Path) -> int:
        raise AssertionError(f"reader ran for {path}")

    monkeypatch.setattr(devin_shell, "create_review_checkout", fake_create_review_checkout)
    monkeypatch.setattr(devin_shell, "remove_review_checkout", fake_remove_review_checkout)
    devin_fixtures._install_fake_popen_worker(monkeypatch)
    monkeypatch.setattr(checkout, "_prior_inconclusive_count", forbidden_reader)

    record = devin_shell.launch_devin_session(
        77,
        BRANCH,
        prompt_path,
        repo_root=repo_root,
        sessions_dir=reviews_dir,
        review=True,
        head_sha="abc",
        recovery={"worker_pid": 999},
    )

    assert record.error is None
    assert record.pid == 4242
