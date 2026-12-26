from __future__ import annotations

import subprocess
import tempfile
import time
from pathlib import Path


from _worktree_fixtures import _init_repo as _init_repo_templated
from charlie_work.adapters import SessionDispatchResult, SessionRequest
from charlie_work.config import OrchestratorConfig, build_config_from_data
from charlie_work.host.fakes import FakeWorkerLauncher
from charlie_work.labels import transition
from charlie_work.local_issues import LocalFileGitHub
from charlie_work.paths import runtime_paths
from charlie_work.state import load_state, load_state_locked, save_state, state_lock
from charlie_work.workflow import OrchestratorApp


def new_repo_root() -> Path:
    return Path(tempfile.mkdtemp(prefix="cw-lane-"))


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(repo_root: Path) -> None:
    _init_repo_templated(repo_root)


def _commit_file(repo_root: Path, relpath: str, content: str, message: str) -> str:
    path = repo_root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    _git(repo_root, "add", relpath)
    _git(repo_root, "commit", "-m", message)
    return _git(repo_root, "rev-parse", "HEAD").stdout.strip()


def _make_branch(repo_root: Path, branch: str, relpath: str, content: str) -> str:
    message = f"feat: {relpath}\n".encode()
    content_bytes = content.encode()
    quoted_path = '"' + relpath.replace("\\", "\\\\").replace('"', '\\"') + '"'
    stream = b"".join(
        [
            f"commit refs/heads/{branch}\n".encode(),
            f"committer Test User <test@example.test> {int(time.time())} +0000\n".encode(),
            f"data {len(message)}\n".encode(),
            message,
            f"from refs/heads/main\nM 100644 inline {quoted_path}\n".encode(),
            f"data {len(content_bytes)}\n".encode(),
            content_bytes,
            b"\n",
        ]
    )
    subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo_root,
        input=stream,
        check=True,
        capture_output=True,
    )
    return _git(repo_root, "rev-parse", f"refs/heads/{branch}").stdout.strip()


def _write_issue(
    issues_dir: Path,
    number: int,
    *,
    slug: str = "issue",
    title: str = "Test issue",
    state: str = "open",
    labels: tuple[str, ...] = (),
) -> Path:
    issues_dir.mkdir(parents=True, exist_ok=True)
    labels_yaml = "[" + ", ".join(labels) + "]"
    path = issues_dir / f"{number:03d}_2026-09-17_{slug}.md"
    path.write_text(
        "---\n"
        f'title: "{title}"\n'
        f"state: {state}\n"
        f"labels: {labels_yaml}\n"
        'created: "2026-09-17"\n'
        'author: "test"\n'
        "---\n"
        "Body text.\n",
        encoding="utf-8",
    )
    return path


def _local_config(repo_root: Path, issues_dir: Path, **overrides) -> OrchestratorConfig:
    data: dict = {
        "local_issues": {"enabled": True, "issues_dir": "docs/issues"},
        "dispatch": {"test_command": 'python -c "pass"'},
    }
    for section, values in overrides.items():
        data.setdefault(section, {}).update(values)
    return build_config_from_data(data)


def _app(
    repo_root: Path,
    issues_dir: Path,
    config: OrchestratorConfig | None = None,
) -> OrchestratorApp:
    cfg = config or _local_config(repo_root, issues_dir)
    gh = LocalFileGitHub(repo_root=repo_root, issues_dir=issues_dir)
    paths = runtime_paths(repo_root, cfg.runtime.state_dir)
    return OrchestratorApp(repo_root, paths, cfg, gh)


def _seed_issue_state(
    app: OrchestratorApp,
    issue_number: int,
    *,
    status: str = "dispatched",
    branch: str | None = None,
    title: str = "Test issue",
) -> None:
    with state_lock(app.paths.state_file):
        state = load_state(app.paths.state_file)
        issues = state.setdefault("issues", {})
        issues[str(issue_number)] = {
            "number": issue_number,
            "title": title,
            "status": status,
            **({"branch_name": branch} if branch else {}),
        }
        save_state(app.paths.state_file, state)


def _parked_issue(
    app: OrchestratorApp,
    issues_dir: Path,
    issue_number: int,
    branch: str,
) -> None:
    labels = app.config.labels
    _write_issue(issues_dir, issue_number, labels=(labels.ready, labels.in_progress))
    transition(app.gh, labels, issue_number, "local_work_ready", state_path=app.paths.state_file)
    _seed_issue_state(app, issue_number, branch=branch)


def rework_pending_app(repo: Path) -> OrchestratorApp:
    _init_repo(repo)
    issues_dir = repo / "docs" / "issues"
    head = _make_branch(repo, "agent/issue-7-x", "a.py", "a = 1\n")
    app = _app(repo, issues_dir)
    _parked_issue(app, issues_dir, 7, "agent/issue-7-x")
    app._local_review_packets()
    verdict = app.record_local_review(
        7,
        "request_changes",
        summary="Add coverage for the new path.",
        reviewed_head=head,
        verdict_provenance="fresh_llm_review",
    )
    assert verdict.ok, verdict.message
    state = load_state_locked(app.paths.state_file)
    assert state["issues"]["7"]["status"] == "rework_requested"
    assert (app.paths.prs / "pr-7" / "rework-prompt.md").is_file()
    return app


def spy_dispatch_sessions(fake_host) -> list[SessionRequest]:
    calls: list[SessionRequest] = []

    def _fake(_repo_root, _manifest, _results, _settings, requests):
        calls.extend(requests)
        return [
            SessionDispatchResult(
                issue_number=request.issue_number,
                issue_title=request.issue_title,
                prompt_path=str(request.prompt_path),
                branch_name=request.branch_name,
                adapter="claude-code",
                ok=True,
            )
            for request in requests
        ]

    fake_host(worker_launch=FakeWorkerLauncher([_fake]))
    return calls
