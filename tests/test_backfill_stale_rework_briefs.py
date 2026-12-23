from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

import _git_templates
from _backfill_gate_fixtures import (
    _deployment_gate_repos as _register_deployment_gate_repos,  # noqa: F401 -- registers fixture
    _make_repo_with_fix,
    _make_repo_without_fix,
)
from _script_loader import load_script_module
from _worktree_fixtures import _init_repo
from charlie_work.workflow import _is_verdict_newer_than_brief


def _load_backfill_script() -> ModuleType:
    path = Path(__file__).parent.parent / "scripts" / "backfill_stale_rework_briefs.py"
    return load_script_module(path, "backfill_stale_rework_briefs")


@pytest.fixture(scope="module")
def bf() -> ModuleType:
    return _load_backfill_script()


@pytest.fixture(scope="module", autouse=True)
def _warm_plain_git_template(
    tmp_path_factory: pytest.TempPathFactory,
) -> _git_templates.EnvKey | None:
    if not _git_templates.reuse_enabled():
        return None
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("GIT_CONFIG_COUNT", "1")
        mp.setenv("GIT_CONFIG_KEY_0", "core.longpaths")
        mp.setenv("GIT_CONFIG_VALUE_0", "true")
        _init_repo(tmp_path_factory.mktemp("plain-template-warmup") / "repo")
        return _git_templates.env_fingerprint()


def _write_pr(
    prs_root: Path,
    pr_number: int,
    *,
    decision: str = "request_changes",
    brief: str | None = "brief content",
    verdict_mtime_ns: int,
    brief_mtime_ns: int | None = None,
) -> tuple[Path, Path | None]:
    pr_dir = prs_root / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True)
    decision_path = pr_dir / "review-decision.json"
    decision_path.write_text(
        f'{{"decision": "{decision}", "pr_number": {pr_number}}}', encoding="utf-8"
    )
    import os

    os.utime(decision_path, ns=(verdict_mtime_ns, verdict_mtime_ns))

    brief_path: Path | None = None
    if brief is not None:
        brief_path = pr_dir / "rework-prompt.md"
        brief_path.write_text(brief, encoding="utf-8")
        assert brief_mtime_ns is not None
        os.utime(brief_path, ns=(brief_mtime_ns, brief_mtime_ns))
    return decision_path, brief_path


class FakeGitHub:
    def __init__(self, open_prs: set[int]) -> None:
        self.open_prs = open_prs
        self.calls: list[int] = []

    def pr_view(self, number: int) -> dict:
        self.calls.append(number)
        return {"state": "OPEN" if number in self.open_prs else "CLOSED"}


class FailingGitHub:
    def pr_view(self, number: int):
        from charlie_work.github import GitHubError

        raise GitHubError("gh: rate limited")


def test_bump_flips_real_gate(tmp_path: Path, bf: ModuleType) -> None:
    base_ns = 1_700_000_000_000_000_000
    decision_path, brief_path = _write_pr(
        tmp_path,
        1,
        verdict_mtime_ns=base_ns,
        brief_mtime_ns=base_ns + 5_000_000,
    )
    assert brief_path is not None

    assert _is_verdict_newer_than_brief(decision_path, brief_path) is False

    candidate = bf.Candidate(
        pr_number=1,
        decision_path=decision_path,
        brief_path=brief_path,
        verdict_mtime_ns=decision_path.stat().st_mtime_ns,
        brief_mtime_ns=brief_path.stat().st_mtime_ns,
        decision="request_changes",
    )
    bf.bump_verdict_mtime(candidate)

    assert _is_verdict_newer_than_brief(decision_path, brief_path) is True


def test_bump_does_not_touch_brief_content_or_mtime(tmp_path: Path, bf: ModuleType) -> None:
    base_ns = 1_700_000_000_000_000_000
    decision_path, brief_path = _write_pr(
        tmp_path, 1, verdict_mtime_ns=base_ns, brief_mtime_ns=base_ns
    )
    assert brief_path is not None
    before_brief_mtime = brief_path.stat().st_mtime_ns
    before_brief_text = brief_path.read_text(encoding="utf-8")
    before_decision_text = decision_path.read_text(encoding="utf-8")

    candidate = bf.Candidate(
        pr_number=1,
        decision_path=decision_path,
        brief_path=brief_path,
        verdict_mtime_ns=decision_path.stat().st_mtime_ns,
        brief_mtime_ns=brief_path.stat().st_mtime_ns,
        decision="request_changes",
    )
    bf.bump_verdict_mtime(candidate)

    assert brief_path.stat().st_mtime_ns == before_brief_mtime
    assert brief_path.read_text(encoding="utf-8") == before_brief_text
    assert decision_path.read_text(encoding="utf-8") == before_decision_text


def test_derive_entries_buckets_and_funnel(tmp_path: Path, bf: ModuleType) -> None:
    prs_root = tmp_path / "prs"
    base = 1_700_000_000_000_000_000

    margin = 5_000_000
    _write_pr(prs_root, 1, decision="request_changes", brief=None, verdict_mtime_ns=base)
    _write_pr(
        prs_root,
        2,
        decision="request_changes",
        verdict_mtime_ns=base + margin,
        brief_mtime_ns=base,
    )
    _write_pr(
        prs_root,
        3,
        decision="request_changes",
        verdict_mtime_ns=base,
        brief_mtime_ns=base + margin,
    )
    _write_pr(
        prs_root,
        4,
        decision="request_changes",
        verdict_mtime_ns=base,
        brief_mtime_ns=base + margin,
    )
    _write_pr(
        prs_root, 5, decision="approved", verdict_mtime_ns=base, brief_mtime_ns=base + margin
    )

    gh = FakeGitHub(open_prs={1, 2, 3})

    entries, counts = bf.derive_entries(prs_root, gh)

    assert counts.verdict_dirs_total == 5
    assert counts.unreadable_decision == 0
    assert counts.brief_absent == 1
    assert counts.will_self_heal == 1
    assert counts.will_not_regenerate == 3

    assert counts.request_changes_total == 4
    assert counts.request_changes_brief_absent_total == 1
    assert counts.request_changes_brief_absent_open == 1
    assert counts.request_changes_will_self_heal_total == 1
    assert counts.request_changes_will_self_heal_open == 1
    assert counts.request_changes_will_not_regenerate_total == 2
    assert counts.request_changes_will_not_regenerate_open == 1

    assert 5 not in gh.calls
    assert set(gh.calls) == {1, 2, 3, 4}

    candidates, excluded_present = bf.select_candidates(entries, exclude=set())
    assert [c.pr_number for c in candidates] == [3]
    assert excluded_present == []


def test_derive_entries_gh_failure_is_not_treated_as_closed(
    tmp_path: Path, bf: ModuleType
) -> None:
    prs_root = tmp_path / "prs"
    base = 1_700_000_000_000_000_000
    _write_pr(
        prs_root, 9, decision="request_changes", verdict_mtime_ns=base, brief_mtime_ns=base + 10
    )

    entries, counts = bf.derive_entries(prs_root, FailingGitHub())

    assert len(entries) == 1
    assert entries[0].is_open is None
    assert counts.request_changes_will_not_regenerate_open == 0
    candidates, _ = bf.select_candidates(entries, exclude=set())
    assert candidates == []


def test_select_candidates_respects_exclude(tmp_path: Path, bf: ModuleType) -> None:
    prs_root = tmp_path / "prs"
    base = 1_700_000_000_000_000_000
    _write_pr(
        prs_root, 10, decision="request_changes", verdict_mtime_ns=base, brief_mtime_ns=base + 10
    )
    _write_pr(
        prs_root, 11, decision="request_changes", verdict_mtime_ns=base, brief_mtime_ns=base + 10
    )
    gh = FakeGitHub(open_prs={10, 11})
    entries, _ = bf.derive_entries(prs_root, gh)

    candidates, excluded_present = bf.select_candidates(entries, exclude={11, 999})
    assert [c.pr_number for c in candidates] == [10]
    assert excluded_present == [11]


def test_parse_exclude(bf: ModuleType) -> None:
    assert bf._parse_exclude(None) == set()
    assert bf._parse_exclude("") == set()
    assert bf._parse_exclude("696") == {696}
    assert bf._parse_exclude("696,700, 683") == {696, 700, 683}
    assert bf._parse_exclude("696,696") == {696}


_CRASH_BODY = "## Reviewer session summary (no verdict produced)\n\nNo verdict was produced."


def test_decision_has_crash_signature_new_shape_external_findings(bf: ModuleType) -> None:
    decision = {"decision": "request_changes", "external_findings": [_CRASH_BODY]}
    assert bf._decision_has_crash_signature(decision) is True


def test_decision_has_crash_signature_old_shape_external_channel(bf: ModuleType) -> None:
    decision = {
        "decision": "request_changes",
        "findings_channel": "external",
        "required_changes": [_CRASH_BODY],
    }
    assert bf._decision_has_crash_signature(decision) is True


def test_decision_has_crash_signature_old_shape_non_external_channel_ignored(
    bf: ModuleType,
) -> None:
    decision = {
        "decision": "request_changes",
        "required_changes": [_CRASH_BODY],
    }
    assert bf._decision_has_crash_signature(decision) is False


def test_decision_has_crash_signature_false_for_genuine_findings(bf: ModuleType) -> None:
    decision = {
        "decision": "request_changes",
        "findings_channel": "external",
        "required_changes": ["the migration script drops the index without a guard"],
        "external_findings": ["the migration script drops the index without a guard"],
    }
    assert bf._decision_has_crash_signature(decision) is False


def _write_pr_json(
    prs_root: Path,
    pr_number: int,
    decision_json: dict,
    *,
    verdict_mtime_ns: int,
    brief_mtime_ns: int,
    brief: str = "brief content",
) -> tuple[Path, Path]:
    import os

    pr_dir = prs_root / f"pr-{pr_number}"
    pr_dir.mkdir(parents=True)
    decision_path = pr_dir / "review-decision.json"
    decision_path.write_text(json.dumps(decision_json), encoding="utf-8")
    os.utime(decision_path, ns=(verdict_mtime_ns, verdict_mtime_ns))

    brief_path = pr_dir / "rework-prompt.md"
    brief_path.write_text(brief, encoding="utf-8")
    os.utime(brief_path, ns=(brief_mtime_ns, brief_mtime_ns))
    return decision_path, brief_path


def test_select_candidates_crash_signature_only_narrows_pool(
    tmp_path: Path, bf: ModuleType
) -> None:
    prs_root = tmp_path / "prs"
    base = 1_700_000_000_000_000_000
    margin = 5_000_000

    _write_pr_json(
        prs_root,
        30,
        {
            "decision": "request_changes",
            "pr_number": 30,
            "external_findings": [_CRASH_BODY],
        },
        verdict_mtime_ns=base,
        brief_mtime_ns=base + margin,
    )
    _write_pr_json(
        prs_root,
        31,
        {
            "decision": "request_changes",
            "pr_number": 31,
            "external_findings": ["a genuine, non-crash finding"],
        },
        verdict_mtime_ns=base,
        brief_mtime_ns=base + margin,
    )
    gh = FakeGitHub(open_prs={30, 31})
    entries, _ = bf.derive_entries(prs_root, gh)

    default_candidates, _ = bf.select_candidates(entries, exclude=set())
    assert {c.pr_number for c in default_candidates} == {30, 31}

    narrowed_candidates, _ = bf.select_candidates(
        entries, exclude=set(), crash_signature_only=True
    )
    assert [c.pr_number for c in narrowed_candidates] == [30]


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


@pytest.fixture
def tiny_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _init_repo(repo)
    return repo


def test_deployment_gate_fails_when_fix_not_merged(tiny_git_repo: Path, bf: ModuleType) -> None:
    _git(tiny_git_repo, "checkout", "-q", "-b", "fix-branch")
    (tiny_git_repo / "b.txt").write_text("b", encoding="utf-8")
    _git(tiny_git_repo, "add", "b.txt")
    _git(tiny_git_repo, "commit", "-q", "-m", "the fix")
    fix_sha = _git(tiny_git_repo, "rev-parse", "HEAD").stdout.strip()
    _git(tiny_git_repo, "checkout", "-q", "-")

    ok, failures = bf.check_deployment_gate(tiny_git_repo, [fix_sha])
    assert ok is False
    assert len(failures) == 1
    assert fix_sha in failures[0]


def test_deployment_gate_passes_once_fix_is_ancestor(
    deployment_gate_repos: tuple[Path, str, Path], bf: ModuleType
) -> None:
    repo_with_fix, fix_sha, _ = deployment_gate_repos

    ok, failures = bf.check_deployment_gate(repo_with_fix, [fix_sha])
    assert ok is True
    assert failures == []


def test_deployment_gate_requires_all_of_multiple_commits(
    tiny_git_repo: Path, bf: ModuleType
) -> None:
    _git(tiny_git_repo, "checkout", "-q", "-b", "fix-branch")
    (tiny_git_repo / "b.txt").write_text("b", encoding="utf-8")
    _git(tiny_git_repo, "add", "b.txt")
    _git(tiny_git_repo, "commit", "-q", "-m", "fix one")
    fix_one = _git(tiny_git_repo, "rev-parse", "HEAD").stdout.strip()

    unrelated_sha = "0" * 40
    ok, failures = bf.check_deployment_gate(tiny_git_repo, [fix_one, unrelated_sha])
    assert ok is False
    assert len(failures) == 1


def test_repo_builders_go_through_the_git_template(tmp_path: Path) -> None:
    import _git_templates

    before = _git_templates._REGISTRY.materialized["plain"]
    repo, fix_sha = _make_repo_with_fix(tmp_path, "with-fix")
    assert _git_templates._REGISTRY.materialized["plain"] == before + 1
    assert _git(repo, "rev-parse", "--verify", f"{fix_sha}^{{commit}}").stdout.strip()
    without = _make_repo_without_fix(tmp_path, "without-fix")
    assert _git_templates._REGISTRY.materialized["plain"] == before + 2
    assert (without / ".git" / "refs" / "heads" / "main").read_text(encoding="ascii").strip()


@pytest.mark.skipif(
    not _git_templates.reuse_enabled(),
    reason="CI_FLEET_TEST_REUSE=off forces the fresh path; there is no template to pin",
)
def test_plain_git_template_warmed_by_module_setup(
    _warm_plain_git_template: _git_templates.EnvKey | None, tmp_path: Path
) -> None:
    warmed_env = _warm_plain_git_template
    call_env = _git_templates.env_fingerprint()
    assert warmed_env == call_env, (
        "module warm-up ran under a different env fingerprint than the call "
        "phase; its template can never be looked up"
    )
    registry = _git_templates._REGISTRY
    assert registry.lookup("plain") is not None, (
        "no plain template under the call-phase fingerprint; the warm-up took the fresh path"
    )
    keys_before = set(registry._templates)
    copies_before = registry.materialized["plain"]
    _init_repo(tmp_path / "probe")
    assert registry.materialized["plain"] == copies_before + 1
    assert set(registry._templates) == keys_before, (
        "the call phase built a new plain template instead of copying the warmed one"
    )


def test_deployment_gate_anchors_to_renderer_not_state_repo(
    deployment_gate_repos: tuple[Path, str, Path], bf: ModuleType
) -> None:
    renderer_repo, fix_sha, state_repo = deployment_gate_repos

    ok, failures = bf.check_deployment_gate(renderer_repo, [fix_sha])
    assert ok is True
    assert failures == []

    ok, failures = bf.check_deployment_gate(state_repo, [fix_sha])
    assert ok is False
    assert len(failures) == 1
    assert "128" in failures[0]


def test_deployment_gate_pass_never_resolves_head(
    deployment_gate_repos: tuple[Path, str, Path],
    bf: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_with_fix, fix_sha, _ = deployment_gate_repos

    def _boom(_repo: Path) -> str:
        raise AssertionError("_current_head ran on the all-pass path")

    monkeypatch.setattr(bf, "_current_head", _boom)
    ok, failures = bf.check_deployment_gate(repo_with_fix, [fix_sha])
    assert ok is True
    assert failures == []


def test_main_renderer_repo_separates_gate_from_state_repo(
    deployment_gate_repos: tuple[Path, str, Path],
    tmp_path: Path,
    bf: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(tmp_path / "fleet-dir"))
    renderer_repo, fix_sha, state_repo = deployment_gate_repos

    rc = bf.main(
        [
            "--repo",
            str(state_repo),
            "--renderer-repo",
            str(renderer_repo),
            "--require-commit",
            fix_sha,
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Deployment gate: PASS" in out
    assert str(renderer_repo) in out
    assert "Renderer repo (deployment gate anchor)" in out


def test_main_gate_fails_when_renderer_lacks_fix_even_if_state_repo_has_it(
    deployment_gate_repos: tuple[Path, str, Path],
    tmp_path: Path,
    bf: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(tmp_path / "fleet-dir"))
    state_repo, fix_sha, renderer_repo = deployment_gate_repos

    rc = bf.main(
        [
            "--repo",
            str(state_repo),
            "--renderer-repo",
            str(renderer_repo),
            "--require-commit",
            fix_sha,
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Deployment gate: FAIL" in out


def test_main_apply_refused_when_renderer_lacks_fix(
    deployment_gate_repos: tuple[Path, str, Path],
    tmp_path: Path,
    bf: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(tmp_path / "fleet-dir"))
    state_repo, fix_sha, renderer_repo = deployment_gate_repos

    rc = bf.main(
        [
            "--repo",
            str(state_repo),
            "--renderer-repo",
            str(renderer_repo),
            "--require-commit",
            fix_sha,
            "--apply",
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "Deployment gate: FAIL" in captured.out
    assert "ABORT" in captured.err


def test_main_renderer_repo_defaults_to_repo(
    deployment_gate_repos: tuple[Path, str, Path],
    tmp_path: Path,
    bf: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    monkeypatch.setenv("CHARLIE_WORK_FLEET_DIR", str(tmp_path / "fleet-dir"))
    repo, fix_sha, _ = deployment_gate_repos

    rc = bf.main(["--repo", str(repo), "--require-commit", fix_sha])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Deployment gate: PASS" in out
    assert "Renderer repo (deployment gate anchor)" not in out


def test_manifest_roundtrip_detects_regeneration(tmp_path: Path, bf: ModuleType) -> None:
    prs_root = tmp_path / "prs"
    base = 1_700_000_000_000_000_000
    decision_path, brief_path = _write_pr(
        prs_root,
        20,
        decision="request_changes",
        brief="old renderer output",
        verdict_mtime_ns=base,
        brief_mtime_ns=base + 10,
    )
    assert brief_path is not None
    candidate = bf.Candidate(
        pr_number=20,
        decision_path=decision_path,
        brief_path=brief_path,
        verdict_mtime_ns=base,
        brief_mtime_ns=base + 10,
        decision="request_changes",
    )
    manifest_path = tmp_path / "manifest.json"
    bf.write_verification_manifest(manifest_path, [candidate])
    assert manifest_path.exists()

    assert bf.check_regenerated(manifest_path) == 1

    brief_path.write_text("new renderer output with real findings", encoding="utf-8")
    assert bf.check_regenerated(manifest_path) == 0


def test_check_regenerated_missing_manifest(tmp_path: Path, bf: ModuleType) -> None:
    assert bf.check_regenerated(tmp_path / "does-not-exist.json") == 1


def test_hash_file_is_sha256(tmp_path: Path, bf: ModuleType) -> None:
    import hashlib

    p = tmp_path / "f.txt"
    p.write_text("hello", encoding="utf-8")
    assert bf._hash_file(p) == hashlib.sha256(b"hello").hexdigest()
