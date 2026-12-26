from __future__ import annotations

import ast
import base64
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from _fakes_github import FakeGitHub
from charlie_work import github as github_module


def test_fake_github_default_pr_head_is_indexed() -> None:
    gh = FakeGitHub()
    assert "sha-abc123" in gh.commits
    assert gh.commits["sha-abc123"]["parents"] == [{"sha": "base-sha"}]
    assert gh.base_head_sha in gh.commits
    result = gh.compare("main", "sha-abc123")
    assert result is not None
    assert result["merge_base_commit"]["sha"] == gh.base_head_sha


def test_fake_github_merge_base_criss_cross_is_deterministic() -> None:
    tests_dir = Path(__file__).parent
    source = (tests_dir / "_fakes_github.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    klass = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "FakeGitHub"
    )
    wanted = {"_ancestors", "_merge_base"}
    found = {
        node.name: ast.get_source_segment(source, node)
        for node in klass.body
        if isinstance(node, ast.FunctionDef) and node.name in wanted
    }
    missing = wanted - found.keys()
    assert not missing, (
        f"merge-base harness methods missing from _fakes_github.py: {sorted(missing)}"
    )
    methods = "\n".join(textwrap.dedent(seg) for seg in found.values())
    payload = base64.b64encode(methods.encode("utf-8")).decode("ascii")
    graph = (
        '{"R": {"parents": []},'
        '"A1": {"parents": [{"sha": "R"}]},'
        '"B1": {"parents": [{"sha": "R"}]},'
        '"A2": {"parents": [{"sha": "A1"}, {"sha": "B1"}]},'
        '"B2": {"parents": [{"sha": "B1"}, {"sha": "A1"}]}}'
    )
    code = "\n".join(
        [
            "import ast, base64, sys, textwrap",
            "methods = base64.b64decode(sys.argv[1]).decode('utf-8')",
            "prog = 'class FakeMergeBase:\\n' + textwrap.indent(methods, '    ')",
            "ns = {}",
            "exec(compile(prog, '<test_fake_github_merge_base>', 'exec'), ns)",
            "gh = ns['FakeMergeBase']()",
            "gh.commits = " + graph,
            'print(gh._merge_base("A2", "B2"))',
        ]
    )
    results: dict[str, str] = {}
    for seed in range(5):
        env = os.environ.copy()
        env["PYTHONHASHSEED"] = str(seed)
        proc = subprocess.run(
            [sys.executable, "-S", "-c", code, payload],
            env=env,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"subprocess for PYTHONHASHSEED={seed} exited {proc.returncode}.\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        results[str(seed)] = proc.stdout.strip()
    distinct = set(results.values())
    assert len(distinct) == 1, f"merge_base varied across hash seeds (seed -> result): {results}"

    stub_result = next(iter(distinct))
    assert stub_result == "A1", f"expected merge base A1, got {stub_result!r}"
    real_gh = FakeGitHub()
    real_gh.commits = {
        "R": {"parents": []},
        "A1": {"parents": [{"sha": "R"}]},
        "B1": {"parents": [{"sha": "R"}]},
        "A2": {"parents": [{"sha": "A1"}, {"sha": "B1"}]},
        "B2": {"parents": [{"sha": "B1"}, {"sha": "A1"}]},
    }
    real_gh.base_head_sha = "A2"
    assert stub_result == real_gh._merge_base("A2", "B2")


def test_base_fake_github_merged_prs_for_issue_returns_typed_result() -> None:
    fake_gh = FakeGitHub()
    fake_gh.prs[0]["state"] = "MERGED"

    result = fake_gh.merged_prs_for_issue(123, "agent/issue-")

    assert isinstance(result, github_module.MergedPRSearchResult)
    assert result.ok is True
    assert [pr["number"] for pr in result] == [456]
    empty = fake_gh.merged_prs_for_issue(999, "agent/issue-")
    assert isinstance(empty, github_module.MergedPRSearchResult)
    assert empty.ok is True
    assert list(empty) == []
