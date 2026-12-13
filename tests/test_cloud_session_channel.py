"""Tests for the three provider-agnostic cloud-session modules."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

from charlie_work.cloud_session import aux_branch, bootstrap, driver, outcome
from charlie_work.subprocess_runner import no_console_window_kwargs
from charlie_work.verified_no_changes import VERIFIED_NO_CHANGES_OUTCOME


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


@pytest.fixture
def clone(tmp_path: Path) -> Path:
    """A clone whose ``origin`` is a local bare repo with one commit on main."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--quiet", "--bare", "--initial-branch=main", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "--quiet", str(origin), str(work))
    (work / "README.md").write_text("seed\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "-m", "seed")
    _git(work, "push", "--quiet", "origin", "HEAD:refs/heads/main")
    return work


def test_file_branch_round_trip(clone: Path) -> None:
    commit = aux_branch.push_file_branch(
        clone, "fleet-prompt/issue-7-a1", "worker-prompt.md", "do it\n"
    )

    assert aux_branch.remote_heads(clone, ["fleet-prompt/issue-7-a1", "missing"]) == {
        "fleet-prompt/issue-7-a1": commit
    }
    assert (
        aux_branch.read_file_branch(clone, "fleet-prompt/issue-7-a1", "worker-prompt.md")
        == "do it"
    )
    # Parentless: the branch carries the one file and none of the repo's history.
    assert _git(clone, "rev-list", "--count", commit) == "1"
    assert _git(clone, "ls-tree", "--name-only", commit) == "worker-prompt.md"


def test_file_branch_content_is_byte_exact(clone: Path) -> None:
    commit = aux_branch.push_file_branch(
        clone, "fleet-prompt/issue-7-a1", "worker-prompt.md", "a\nb\n"
    )
    raw = subprocess.run(
        ["git", "cat-file", "-p", f"{commit}:worker-prompt.md"],
        cwd=clone,
        capture_output=True,
        check=True,
    )
    assert raw.stdout == b"a\nb\n"


def test_file_branch_leaves_checkout_untouched(clone: Path) -> None:
    before = (_git(clone, "rev-parse", "HEAD"), _git(clone, "status", "--porcelain"))
    aux_branch.push_file_branch(clone, "fleet-prompt/issue-7-a1", "worker-prompt.md", "x")
    assert (_git(clone, "rev-parse", "HEAD"), _git(clone, "status", "--porcelain")) == before


def test_read_absent_branch_or_file_is_none(clone: Path) -> None:
    aux_branch.push_file_branch(clone, "fleet-outcome/issue-7-a1", "worker-outcome.json", "{}")
    assert (
        aux_branch.read_file_branch(clone, "fleet-outcome/issue-9-a1", "worker-outcome.json")
        is None
    )
    assert aux_branch.read_file_branch(clone, "fleet-outcome/issue-7-a1", "other.json") is None


def test_delete_branch(clone: Path) -> None:
    aux_branch.push_file_branch(clone, "fleet-prompt/issue-7-a1", "worker-prompt.md", "x")
    assert aux_branch.delete_branch(clone, "fleet-prompt/issue-7-a1") is True
    assert aux_branch.remote_heads(clone, ["fleet-prompt/issue-7-a1"]) == {}
    # Deleting a branch that is already gone is not a failure.
    assert aux_branch.delete_branch(clone, "fleet-prompt/issue-7-a1") is True


def _push_raw_file_branch(repo: Path, branch: str, filename: str, data: bytes) -> None:
    def git(*args: str, stdin: bytes | None = None) -> str:
        proc = subprocess.run(
            ["git", *args], cwd=repo, input=stdin, capture_output=True, check=True
        )
        return proc.stdout.decode("utf-8").strip()

    blob = git("hash-object", "-w", "--stdin", stdin=data)
    tree = git("mktree", stdin=f"100644 blob {blob}\t{filename}\n".encode())
    commit = git("-c", "user.name=t", "-c", "user.email=t@t", "commit-tree", tree, "-m", "raw")
    git("push", "--quiet", "origin", f"{commit}:refs/heads/{branch}")


def test_non_utf8_file_reads_back_as_text_that_outcome_rejects(clone: Path) -> None:
    _push_raw_file_branch(clone, "fleet-outcome/issue-7-a1", "worker-outcome.json", b"\xff\xfe{")
    text = aux_branch.read_file_branch(clone, "fleet-outcome/issue-7-a1", "worker-outcome.json")
    assert isinstance(text, str)
    assert "�" in text
    assert outcome.parse_outcome(text) is None


def test_git_is_given_a_timeout(clone: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(stdout=b"")
    monkeypatch.setattr(aux_branch.subprocess, "run", recorder)
    aux_branch.push_head(clone, "b")
    assert recorder.calls[0][1]["timeout"] == aux_branch.GIT_TIMEOUT_SECONDS


@pytest.mark.parametrize(
    "failure",
    [subprocess.TimeoutExpired(["git"], 1), FileNotFoundError("git"), PermissionError("git")],
)
def test_a_git_that_cannot_run_is_an_aux_branch_error(
    clone: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    def fail(argv: list[str], **kwargs: object) -> None:
        raise failure

    monkeypatch.setattr(aux_branch.subprocess, "run", fail)
    with pytest.raises(aux_branch.AuxBranchError, match="git push .*could not run") as caught:
        aux_branch.push_head(clone, "b")
    assert caught.value.__cause__ is failure


def test_push_file_branch_replaces_an_existing_branch_only_when_forced(clone: Path) -> None:
    aux_branch.push_file_branch(clone, "b", "f", "one")
    with pytest.raises(aux_branch.AuxBranchError, match="git push"):
        aux_branch.push_file_branch(clone, "b", "f", "two")
    assert aux_branch.read_file_branch(clone, "b", "f") == "one"

    aux_branch.push_file_branch(clone, "b", "f", "two", force=True)

    assert aux_branch.read_file_branch(clone, "b", "f") == "two"


def test_push_failure_raises(tmp_path: Path) -> None:
    _git(tmp_path, "init", "--quiet", str(tmp_path / "lonely"))
    with pytest.raises(aux_branch.AuxBranchError, match="git push"):
        aux_branch.push_file_branch(tmp_path / "lonely", "b", "f", "x")


_HEAD = "a" * 40
_PUSH = {"push_succeeded": True, "head_sha": _HEAD, "pr_title": "fix: x", "pr_body": "Fixes #7"}


def test_push_outcome_accepted() -> None:
    assert outcome.parse_outcome(json.dumps(_PUSH)) == _PUSH


def test_blocked_outcome_accepted() -> None:
    blocked = {"outcome": "blocked", "reason_kind": "needs_host", "detail": "suite needs the host"}
    assert outcome.parse_outcome(json.dumps(blocked)) == blocked


def test_verified_no_changes_outcome_accepted_as_written() -> None:
    verified = {"outcome": VERIFIED_NO_CHANGES_OUTCOME, "detail": "ran the checks; all passed"}
    assert outcome.parse_outcome(json.dumps(verified)) == verified
    bare = {"outcome": VERIFIED_NO_CHANGES_OUTCOME}
    assert outcome.parse_outcome(json.dumps(bare)) == bare


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        json.dumps({**_PUSH, "push_succeeded": False}),
        json.dumps({**_PUSH, "head_sha": "abc123"}),
        json.dumps({**_PUSH, "pr_title": ""}),
        json.dumps({key: value for key, value in _PUSH.items() if key != "pr_body"}),
        json.dumps({"outcome": "blocked"}),
        json.dumps({"outcome": "unknown_outcome", "detail": "d"}),
    ],
)
def test_unusable_outcome_rejected(text: str) -> None:
    assert outcome.parse_outcome(text) is None
    assert outcome.outcome_problem(text) is not None


# The shape the rework brief asks for: no title, and a body only when it replaces one.
_REWORK = {"push_succeeded": True, "pr_created": False, "head_sha": _HEAD}


@pytest.mark.parametrize(
    "extra", [{}, {"pr_comment": "re-ran the suite"}, {"pr_body": "Fixes #7", "pr_comment": "c"}]
)
def test_rework_push_outcome_needs_no_title_or_body(extra: dict[str, str]) -> None:
    shape = {**_REWORK, **extra}
    assert outcome.parse_outcome(json.dumps(shape), rework=True) == shape
    assert outcome.outcome_problem(json.dumps(shape), rework=True) is None


def test_rework_push_shape_is_rejected_for_a_branch_with_no_pull_request() -> None:
    text = json.dumps(_REWORK)
    assert outcome.parse_outcome(text) is None
    assert outcome.outcome_problem(text) == "a push outcome needs pr_title and pr_body"


@pytest.mark.parametrize(
    ("shape", "reason"),
    [
        ({**_REWORK, "push_succeeded": False}, "push_succeeded is not true"),
        ({**_REWORK, "head_sha": "abc123"}, "head_sha is not a 40-character commit id"),
        ({"outcome": "blocked"}, "a blocked outcome needs a reason_kind"),
    ],
)
def test_rework_outcome_still_needs_a_verified_push(shape: dict[str, object], reason: str) -> None:
    assert outcome.parse_outcome(json.dumps(shape), rework=True) is None
    assert outcome.outcome_problem(json.dumps(shape), rework=True) == reason


def test_the_reason_an_outcome_is_unusable_quotes_none_of_it() -> None:
    marker = "value-that-must-not-be-logged"
    shapes = [
        {"push_succeeded": marker, "head_sha": marker, "pr_title": marker, "pr_body": marker},
        {**_PUSH, "head_sha": marker},
        {**_PUSH, "pr_title": "", "pr_body": marker},
        {"outcome": "blocked", "reason_kind": 3, "detail": marker},
    ]
    for shape in shapes:
        reason = outcome.outcome_problem(json.dumps(shape))
        assert reason is not None and marker not in reason
    assert outcome.outcome_problem(marker) == "it is not JSON"
    assert outcome.outcome_problem(json.dumps([marker])) == "it is not a JSON object"


class _Recorder:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self._result = SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    def __call__(self, argv: list[str], **kwargs: object) -> SimpleNamespace:
        self.calls.append((argv, kwargs))
        return self._result


def test_subscription_env_drops_only_billing_keys() -> None:
    env = {"PATH": "p", "ANTHROPIC_API_KEY": "k", "ANTHROPIC_AUTH_TOKEN": "t", "HOME": "h"}
    assert driver.subscription_env(env) == {"PATH": "p", "HOME": "h"}


# The shape the fire endpoint returned in the spike, with the id replaced.
_FIRE_OK = (
    '{"claude_code_session_id":"cse_01AbCdEfGhIjKlMnOpQrStUv",'
    '"claude_code_session_url":"https://claude.ai/code/cse_01AbCdEfGhIjKlMnOpQrStUv",'
    '"type":"routine_fire"}'
)


class _Post:
    def __init__(self, status: int | None = 200, text: str = _FIRE_OK) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, object], float]] = []
        self._reply = (status, text)

    def __call__(
        self, url: str, headers: Mapping[str, str], body: bytes, timeout: float
    ) -> tuple[int | None, str]:
        self.calls.append((url, dict(headers), json.loads(body), timeout))
        return self._reply


def _routine(post: _Post, run: _Recorder | None = None) -> driver.ClaudeCloudRoutine:
    return driver.ClaudeCloudRoutine(
        "trig_01Xyz", "FIRE_TOKEN", ("claude",), token="tok", run=run or _Recorder(), post=post
    )


def test_start_fires_the_task_with_the_text_and_token(tmp_path: Path) -> None:
    post = _Post()

    start = _routine(post).start(
        "fleet-prompt/issue-7-a1",
        cwd=tmp_path,
        session_name="fleet-issue-7-a1",
        env={"PATH": "p"},
    )

    url, headers, body, _timeout = post.calls[0]
    assert url == "https://api.anthropic.com/v1/claude_code/routines/trig_01Xyz/fire"
    assert headers["Authorization"] == "Bearer tok"
    assert headers["anthropic-version"] == "2023-06-01"
    assert body == {"text": "fleet-prompt/issue-7-a1"}
    assert start == driver.CloudStart(
        ok=True,
        session_id="cse_01AbCdEfGhIjKlMnOpQrStUv",
        url="https://claude.ai/code/cse_01AbCdEfGhIjKlMnOpQrStUv",
        output=_FIRE_OK,
        returncode=200,
    )


@pytest.mark.parametrize(
    ("status", "text"),
    [
        (401, '{"error":{"message":"Token is not authorized for this routine"}}'),
        (429, '{"error":{"type":"rate_limit_error"}}'),
        (200, "not json"),
        (200, '{"type":"routine_fire"}'),
        (None, "URLError: timed out"),
    ],
)
def test_fire_without_a_created_session_is_not_ok(
    tmp_path: Path, status: int | None, text: str
) -> None:
    start = _routine(_Post(status, text)).start(
        "fleet-prompt/x", cwd=tmp_path, session_name="n", env={}
    )
    assert start.ok is False
    assert start.session_id == ""
    assert start.output == text
    assert start.returncode == status


@pytest.mark.parametrize(
    ("trigger_id", "token", "missing"),
    [("", "tok", "trigger id"), ("trig_01Xyz", "", "FIRE_TOKEN")],
)
def test_start_without_trigger_or_token_fires_nothing(
    tmp_path: Path, trigger_id: str, token: str, missing: str
) -> None:
    post = _Post()
    routine = driver.ClaudeCloudRoutine(trigger_id, "FIRE_TOKEN", token=token, post=post)
    start = routine.start("fleet-prompt/x", cwd=tmp_path, session_name="n", env={})
    assert start.ok is False
    assert missing in start.output
    assert post.calls == []


def test_send_queues_a_message_without_billing_keys(tmp_path: Path) -> None:
    run = _Recorder(stdout='{"ok":true}')
    sent = _routine(_Post(), run).send(
        "cse_01AbC", "stop", cwd=tmp_path, env={"ANTHROPIC_API_KEY": "k", "PATH": "p"}
    )
    argv, kwargs = run.calls[0]
    assert sent is True
    assert argv == ["claude", "-p", "stop", "--cloud", "cse_01AbC", "--output-format", "json"]
    assert kwargs["env"] == {"PATH": "p"}
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert {k: kwargs[k] for k in no_console_window_kwargs()} == no_console_window_kwargs()


def test_send_failure_or_timeout_is_false(tmp_path: Path) -> None:
    def boom(argv: list[str], **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(argv, 1)

    failing = _routine(_Post(), _Recorder(returncode=1))
    assert failing.send("cse_1", "stop", cwd=tmp_path, env={}) is False
    timing_out = driver.ClaudeCloudRoutine("t", "E", run=boom, post=_Post())
    assert timing_out.send("cse_1", "stop", cwd=tmp_path, env={}) is False


@pytest.mark.parametrize("bad", ["main", "fleet-prompt/a b", "fleet-prompt/a\nrm"])
def test_fire_text_is_only_a_prompt_branch(bad: str) -> None:
    assert bootstrap.build_fire_text("fleet-prompt/issue-7-a1") == "fleet-prompt/issue-7-a1"
    with pytest.raises(ValueError):
        bootstrap.build_fire_text(bad)


def test_task_prompt_names_the_prefix_and_the_prompt_file() -> None:
    assert bootstrap.PROMPT_BRANCH_PREFIX in bootstrap.TASK_PROMPT
    assert outcome.PROMPT_FILENAME in bootstrap.TASK_PROMPT
    assert "\n" not in bootstrap.TASK_PROMPT
